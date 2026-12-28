import contextlib
import fcntl
import importlib.util
import io
import json
import datetime
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest
import threading
from unittest import mock


SPEC = importlib.util.spec_from_file_location('review_bot', Path(__file__).with_name('review_bot.py'))
review_bot = importlib.util.module_from_spec(SPEC)
# dataclass가 문자열 타입 표기를 풀 때 sys.modules에서 모듈을 찾는다.
sys.modules['review_bot'] = review_bot
SPEC.loader.exec_module(review_bot)

REPO = 'acme/widgets'
HEAD = 'a' * 40
NEW_HEAD = 'b' * 40
REVIEW_URL = 'https://github.com/acme/widgets/pull/7#pullrequestreview-11'
REQUESTED_AT = '2026-11-25T01:00:00Z'
REQUESTED_AGAIN_AT = '2026-11-25T03:00:00Z'
NOW = datetime.datetime(2026, 11, 26, tzinfo=datetime.timezone.utc)


class Crash(Exception):
    """봇 프로세스가 그 자리에서 죽은 것처럼 실행을 끊는다."""


def pull_request(number=7, head=HEAD, state='OPEN', repo=REPO):
    return {'number': number, 'headRefOid': head, 'url': f'https://github.com/{repo}/pull/{number}', 'state': state,
            'isDraft': False, 'title': f'PR {number}', 'repository': {'nameWithOwner': repo}}


def search_node(pull, requester, requested_at, fork=False):
    """GraphQL 검색 결과의 PR 노드. 팀에 온 요청은 `... on User` 조각이 비어 login이 없다."""
    events = [{'createdAt': '2026-11-01T00:00:00Z', 'actor': {'login': requester}, 'requestedReviewer': {}},
              {'createdAt': requested_at, 'actor': {'login': requester}, 'requestedReviewer': {'login': 'me'}}]
    return {'number': pull['number'], 'title': pull['title'], 'url': pull['url'], 'headRefOid': pull['headRefOid'],
            'isDraft': pull['isDraft'], 'isCrossRepository': fork, 'repository': pull['repository'], 'timelineItems': {'nodes': events}}


class ReviewBotTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        self.state_dir = root / 'state'
        for name in ('lib', 'skills'):
            (root / 'claude' / name).mkdir(parents=True)
        self.patch('CLAUDE_HOME', root / 'claude')
        self.source_config = root / 'review-sources.json'
        config_patch = mock.patch.object(review_bot.review_sources, 'CONFIG', self.source_config)
        config_patch.start()
        self.addCleanup(config_patch.stop)
        self.clone = root / 'clones/widgets'
        self.clone.mkdir(parents=True)
        self.patch('clone_path', lambda repo: self.clone)
        self.git_calls = []
        self.ancestor_code = 0
        self.patch('git', self.git)
        self.patch('refresh_default_branch', lambda clone: (self.git_calls.append('fetch'), (HEAD, True))[1])
        self.patch('clone_repo', lambda repo, clone: self.git_calls.append('clone'))
        self.switcher = root / 'switcher'
        self.switcher.mkdir()
        (self.switcher / 'config.json').write_text(json.dumps({'fallback': 'account0', 'primary': 'account1'}))
        self.subscriptions = root / 'ai-subscriptions.json'
        setting = mock.patch.object(review_bot.subscriptions, 'SETTINGS_FILE', self.subscriptions, create=True)
        setting.start()
        self.addCleanup(setting.stop)
        self.patch('SWITCHER_DIR', self.switcher)
        self.codex_state = root / 'account-switcher.json'
        self.patch('CODEX_STATE', self.codex_state, create=True)
        self.patch('pause', self.pause)
        self.weekly = [{'percent': 40}, {'percent': 30}]
        self.switcher_answers = True
        self.end_codex = self.patch('end_codex_session', mock.Mock())
        self.url_log = root / 'ai-review-urls.txt'
        self.patch('URL_LOG', self.url_log)
        self.pulls = {7: pull_request()}
        self.requests = {7: {'requester': 'alice', 'requested_at': REQUESTED_AT}}
        self.page_size = 100
        self.now = NOW
        self.draft = {'event': 'APPROVE', 'body': 'LGTM!',
                      'comments': [{'path': 'app.py', 'line': 3, 'side': 'RIGHT', 'body': '이름을 바꾸면 좋겠습니다.'}]}
        self.result_line = '초안 · APPROVE · CRITICAL 0 · INFO 1'
        self.writes_draft = True
        self.heads_after_review = []
        self.my_reviews = {}
        self.remote_reviews = []
        self.remote_comments = []
        self.patch('github_review_rows', lambda endpoint: self.remote_comments if endpoint.endswith('/comments') else self.remote_reviews)
        self.send_failures = []
        self.crashes_after_post = False
        self.sent = []
        self.fetch_pages = self.patch('fetch_review_request_pages', mock.Mock(side_effect=self.search_pages))
        self.patch('fetch_pull_review_pages', self.pull_review_pages)
        self.patch('now', lambda: self.now)
        self.patch('view_pull_request', lambda repo, number: dict(self.pulls[number]))
        self.patch('current_login', lambda: 'me')
        self.patch('my_reviews', self.reviews_on)
        self.patch('send_review', self.send_review)
        self.run_claude = self.patch('run_claude', mock.Mock(side_effect=self.claude))
        self.codex_session = '12345678-1234-4567-89ab-123456789abc'
        self.run_codex = self.patch('run_codex', mock.Mock(side_effect=self.codex), create=True)
        process = mock.patch.object(subprocess, 'run')
        self.run_process = process.start()
        self.addCleanup(process.stop)
        self.register = self.patch('register_launch_agent', mock.Mock())
        self.codex_usage(100, 100)

    def patch(self, name, value, **options):
        patcher = mock.patch.object(review_bot, name, value, **options)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def claude(self, prompt, settings, run_dir, session, servers=None):
        """ai-review --draft처럼 리뷰할 때의 head로 review.json을 쓰고 결과 줄을 낸다."""
        number = int(re.search(r'/pull/(\d+) ', prompt).group(1))
        if self.writes_draft:
            draft = {'commit_id': self.pulls[number]['headRefOid'], **self.draft}
            (run_dir / 'review.json').write_text(json.dumps(draft, ensure_ascii=False))
        if self.heads_after_review:
            self.pulls[number]['headRefOid'] = self.heads_after_review.pop(0)
        return review_bot.ReviewRun(0, f'초안 전문\n\n{self.result_line}', ())

    def search_pages(self):
        nodes = [search_node(self.pulls[number], **request) for number, request in self.requests.items()]
        chunks = [nodes[start:start + self.page_size] for start in range(0, len(nodes), self.page_size)] or [[]]
        return [{'data': {'search': {'nodes': chunk}}} for chunk in chunks]

    def codex_usage(self, company, personal, **state):
        accounts = {name: {'observed_at': self.now.timestamp(), 'account_id': name, 'used_percent': used}
                    for name, used in [('company', company), ('personal', personal)]}
        self.codex_state.write_text(json.dumps({'accounts': accounts, 'status': 'ready', **state}))

    def codex(self, request, since, run_dir, account, servers=None):
        (run_dir / 'review.json').write_text(json.dumps({'commit_id': request['head'], **self.draft}))
        return review_bot.ReviewRun(0, self.result_line, (), self.codex_session)

    def pull_review_pages(self, repo, number):
        pull = self.pulls[number]
        timeline = search_node(pull, **self.requests[number])['timelineItems'] if number in self.requests else {'nodes': []}
        reviewers = [{'requestedReviewer': {'login': 'me'}}] if number in self.requests else []
        node = {**pull, 'isCrossRepository': False, 'timelineItems': timeline, 'reviewRequests': {'nodes': reviewers}}
        return [{'data': {'viewer': {'login': 'me'}, 'repository': {'pullRequest': node, 'nameWithOwner': repo,
                          'visibility': pull['repository'].get('visibility')}}}]

    def pause(self, seconds):
        """기다리는 동안 시계를 돌리고, 읽기 요청이 와 있으면 계정 전환기처럼 두 계정을 읽어 runtime.json에 쓴다."""
        self.now += datetime.timedelta(seconds=seconds)
        if self.switcher_answers and (self.switcher / 'usage_request.json').exists():
            self.answer_switcher()

    def answer_switcher(self, age=0):
        moment = self.now.timestamp() - age
        usage = {f'account{index}': self.switcher_reading(reading, moment) for index, reading in enumerate(self.weekly)}
        (self.switcher / 'runtime.json').write_text(json.dumps({'active': 'account0', 'sampled_at': moment,
                                                               'usage': usage}))
        (self.switcher / 'usage_request.json').unlink(missing_ok=True)

    @staticmethod
    def switcher_reading(reading, moment):
        """전환기 runtime.json의 계정 한 건(usage.{계정}). age초 전에 읽었고, 주간 창은 resets_in초 뒤 초기화된다."""
        window = {'name': 'seven_day', 'percent': reading['percent'], 'resets_at': moment + reading.get('resets_in', 86400)}
        return {'checked_at': moment - reading.get('age', 0), 'stale': reading.get('stale', False), 'windows': [window]}

    def git(self, clone, *args, check=True):
        self.git_calls.append(args[0])
        code = self.ancestor_code if args[0] == 'merge-base' else 0
        return subprocess.CompletedProcess(['git', *args], code, '', '')

    def reviews_on(self, repo, number, login):
        return [(sha, url) for (reviewed, sha), url in self.my_reviews.items() if reviewed == number]

    def send_review(self, repo, number, review):
        self.sent.append(review)
        if self.send_failures:
            raise self.send_failures.pop(0)
        self.my_reviews[(number, review['commit_id'])] = REVIEW_URL
        if self.crashes_after_post:
            self.crashes_after_post = False
            raise Crash()
        return REVIEW_URL

    def bot(self, *args):
        with contextlib.redirect_stdout(io.StringIO()):
            return review_bot.main(['--state-dir', str(self.state_dir), *args])

    def run_bot(self, auto=False):
        return self.bot('run', *(('--auto-repo', REPO) if auto else ()))

    def state(self):
        return json.loads((self.state_dir / 'state.json').read_text())

    def entry(self, number=7):
        repo = self.pulls[number]['repository']['nameWithOwner']
        return self.state()['prs'][f'{repo}#{number}']

    def test_draft_pr_waits_until_ready_even_with_the_same_request(self):
        self.pulls[7]['isDraft'] = True
        self.run_bot(auto=True)
        self.assertEqual(self.state()['prs'], {})
        self.run_claude.assert_not_called()
        self.run_codex.assert_not_called()
        self.assertFalse(self.sent)

        self.pulls[7]['isDraft'] = False
        self.run_bot(auto=True)
        self.assertEqual(self.sent, [{'commit_id': HEAD, **self.draft}])

    def test_manual_review_skips_draft_pr(self):
        self.pulls[7]['isDraft'] = True
        self.assertEqual(self.bot('review', '--repo', REPO, '7'), 0)
        self.run_claude.assert_not_called()
        self.run_codex.assert_not_called()

    def test_pr_converted_to_draft_after_search_is_not_started(self):
        self.fetch_pages.side_effect = None
        self.fetch_pages.return_value = self.search_pages()
        self.pulls[7]['isDraft'] = True
        self.run_bot(auto=True)
        self.run_claude.assert_not_called()
        self.assertEqual(self.state()['queued'], [])
        self.assertEqual(self.state()['activeRequests'], {})
        self.assertEqual(self.state()['prs'], {})

    def test_pr_converted_to_draft_during_review_is_not_posted(self):
        pages = self.pull_review_pages(REPO, 7)
        pages[0]['data']['repository']['pullRequest']['isDraft'] = True
        self.patch('fetch_pull_review_pages', lambda repo, number: pages)
        self.run_bot(auto=True)
        self.assertFalse(self.sent)
        self.assertEqual(self.entry()['status'], 'skipped')

    def test_draft_repo_request_becomes_a_draft_without_writing_to_github(self):
        """초안 레포 요청은 GitHub에 아무것도 올리지 않고, 초안 결과와 이어 받을 세션을 기록한다."""
        self.run_bot()

        prompt, _, _, session, _ = self.run_claude.call_args.args
        entry = self.entry()
        self.assertEqual(self.sent, [])
        self.assertIn(f'{REPO}/pull/7 --draft', prompt)
        self.assertEqual((entry['status'], entry['mode'], entry['sha'], entry['event'], entry['critical'], entry['info']),
                         ('draft', 'draft', HEAD, 'APPROVE', 0, 1))
        self.assertEqual(entry['session'], session)
        self.assertEqual(self.state()['running'], [])
        self.run_process.assert_not_called()

    def test_claude_at_limit_routes_the_waiting_review_to_codex_and_saves_its_session(self):
        self.weekly = [{'percent': 98}, {'percent': 95}]
        self.codex_usage(40, 15)

        self.run_bot()

        self.run_claude.assert_not_called()
        self.assertEqual(self.run_codex.call_args.args[3], 'personal')
        entry = self.entry()
        self.assertEqual((entry['provider'], entry['account'], entry['session'], entry['sha'], entry['status']),
                         ('codex', 'personal', self.codex_session, HEAD, 'draft'))
        self.assertEqual(self.sent, [])
        self.assertIsNone(self.state()['quota'])

    def test_selects_capacity_on_the_account_that_will_run_each_review(self):
        cases = [(12, 80, 40, 'claude'), (45, 23, 31, 'company'), (25, 25, 40, 'claude')]
        for active, company, personal, expected in cases:
            with self.subTest(expected=expected, active=active):
                self.weekly = [{'percent': active}, {'percent': 1}]
                self.answer_switcher()
                self.codex_usage(company, personal)
                self.bot('review', '--repo', REPO, '7')
                entry = self.entry()
                self.assertEqual(entry['account'] if entry['provider'] == 'codex' else entry['provider'], expected)

    def test_three_failures_switch_accounts_even_when_usage_changes_between_polls(self):
        self.codex_usage(5, 0)
        self.subscriptions.write_text(json.dumps({'subscribed': ['codex.company', 'claude.company']}))
        self.run_codex.side_effect = lambda *args: review_bot.ReviewRun(1, 'API Error: unsupported model', ())

        self.run_bot(auto=True)
        self.codex_usage(55, 0)
        self.run_bot(auto=True)
        self.run_bot(auto=True)
        self.assertEqual(self.entry()['failuresByAccount'], {'codex.company': 3})
        self.run_bot(auto=True)
        self.run_bot(auto=True)

        self.assertEqual([call.args[3] for call in self.run_codex.call_args_list], ['company'] * 3)
        self.run_claude.assert_called_once()
        self.assertEqual(self.entry()['status'], 'posted')
        self.assertEqual(len(self.sent), 1)

    def test_incomplete_review_without_account_counts_uses_remaining_attempt_before_switching(self):
        self.subscriptions.write_text(json.dumps({'subscribed': ['codex.company', 'claude.company']}))
        self.codex_usage(55, 100)
        self.state_dir.mkdir()
        entry = {'request': REQUESTED_AT, 'requester': 'alice', 'status': 'failed', 'head': HEAD,
                 'provider': 'codex', 'account': 'company', 'attempts': 2, 'note': '검토 미완료: 실행 이력 확인 필요'}
        review_bot.save_state(self.state_dir, {'prs': {f'{REPO}#7': entry}})
        self.run_codex.return_value = review_bot.ReviewRun(0, '', (), error='검토 미완료: 실행 이력 확인 필요')
        self.run_codex.side_effect = None

        self.run_bot()
        self.assertEqual(self.entry().get('failuresByAccount'), {'codex.company': 3})
        self.run_bot()
        self.run_bot()

        self.run_codex.assert_called_once()
        self.run_claude.assert_called_once()
        self.assertEqual((self.entry()['status'], self.entry()['attempts']), ('draft', 4))
        self.assertFalse(self.sent)

    def test_no_fourth_attempt_and_no_starvation_of_another_review(self):
        self.codex_usage(5, 1)
        self.subscriptions.write_text(json.dumps({'subscribed': ['codex.company', 'claude.company']}))
        self.run_codex.side_effect = lambda *args: review_bot.ReviewRun(1, 'API Error: unavailable', ())
        self.writes_draft = False
        for _ in range(7):
            self.run_bot()
        self.assertEqual(self.entry()['failuresByAccount'], {'codex.company': 3, 'claude.company': 3})
        self.assertEqual(self.run_claude.call_count, 3)
        self.assertEqual(self.run_codex.call_count, 3)
        self.pulls[8] = pull_request(8)
        self.requests[8] = dict(self.requests[7])
        self.run_codex.side_effect = self.codex
        self.run_bot()
        self.assertEqual(self.entry(8)['status'], 'draft')
        self.assertEqual(self.state()['queued'], [])
        self.assertIsNone(self.state()['quota'])

    def test_disabled_account_is_skipped_on_retry_and_can_return_on_new_request(self):
        self.codex_usage(25, 0)
        self.run_codex.side_effect = lambda *args: review_bot.ReviewRun(1, 'API Error: unavailable', ())
        self.run_bot()
        self.subscriptions.write_text(json.dumps({'subscribed': ['codex.company']}))
        self.run_codex.side_effect = self.codex
        self.run_bot()
        self.assertEqual(self.entry()['account'], 'company')
        self.requests[7]['requested_at'] = REQUESTED_AGAIN_AT
        self.subscriptions.write_text(json.dumps({'subscribed': ['codex.personal']}))
        self.run_bot()
        self.assertEqual(self.entry()['account'], 'personal')
        self.assertEqual(self.entry()['attempts'], 1)

    def test_no_subscription_never_runs_manual_or_auto_review(self):
        self.subscriptions.write_text(json.dumps({'subscribed': []}))
        self.codex_usage(0, 0)
        self.run_bot()
        self.assertEqual(self.bot('review', '--repo', REPO, '7'), 1)
        self.run_codex.assert_not_called()
        self.run_claude.assert_not_called()

    def test_manual_and_automatic_attempts_share_the_same_request_budget(self):
        self.codex_usage(12, 15)
        self.run_codex.side_effect = lambda *args: review_bot.ReviewRun(1, 'API Error: unavailable', ())
        self.run_bot()
        for _ in range(3):
            self.bot('review', '--repo', REPO, '7')

        self.assertEqual([call.args[3] for call in self.run_codex.call_args_list], ['company'] * 3 + ['personal'])

    def test_third_attempt_can_succeed_on_the_original_account(self):
        self.codex_usage(12, 15)
        self.run_codex.side_effect = [review_bot.ReviewRun(1, 'API Error: unavailable', ()),
                                      review_bot.ReviewRun(1, 'API Error: unavailable', ())]
        for _ in range(2):
            self.run_bot()
        self.assertEqual(self.entry()['failuresByAccount'], {'codex.company': 2})
        self.run_codex.side_effect = self.codex
        self.run_bot()
        self.assertEqual(self.entry()['status'], 'draft')
        self.assertEqual(self.entry()['account'], 'company')

    def test_disabled_claude_login_cannot_run_after_clone_preparation(self):
        self.subscriptions.write_text(json.dumps({'subscribed': ['claude.company']}))
        self.patch('prepare_clone', lambda *args: self.subscriptions.write_text('{"subscribed":[]}'))
        self.run_bot()
        self.run_claude.assert_not_called()
        self.assertEqual(self.entry()['status'], 'waiting')

    def test_known_eligible_codex_runs_when_claude_cannot_report_its_usage(self):
        self.switcher_answers = False
        self.codex_usage(5, 30, errors={'company': 'UsageUnavailable'})

        self.run_bot(auto=True)

        self.assertEqual(self.run_codex.call_args.args[3], 'personal')
        self.assertEqual(len(self.sent), 1)

    def test_an_old_codex_reading_cannot_start_a_review(self):
        self.codex_usage(10, 20)
        self.now += datetime.timedelta(hours=1)
        self.weekly = [{'percent': 98}, {'percent': 95}]

        self.run_bot()

        self.run_codex.assert_not_called()
        self.run_claude.assert_not_called()
        self.assertEqual(self.state()['quota']['kind'], 'unknown')

    def test_more_used_short_window_decides_the_live_claude_capacity(self):
        self.weekly = [{'percent': 10}, {'percent': 5}]
        self.answer_switcher()
        path = self.switcher / 'runtime.json'
        runtime = json.loads(path.read_text())
        runtime['usage']['account0']['windows'].append({'name': 'five_hour', 'percent': 80})
        path.write_text(json.dumps(runtime))
        self.codex_usage(40, 70)

        self.run_bot()

        self.assertEqual(self.entry()['account'], 'company')

    def test_a_limit_the_switcher_does_not_count_leaves_the_claude_capacity_alone(self):
        """전환기가 기본 모델이 아니라서 판단에서 뺀 모델 전용 한도(binding false)는 Claude 사용률에 넣지 않는다. 12-07 개인 계정의
        Fable 전용 한도 100% 때문에 Opus로 리뷰할 수 있는데도 Codex로 넘기던 사례."""
        self.weekly = [{'percent': 10}, {'percent': 5}]
        self.answer_switcher()
        path = self.switcher / 'runtime.json'
        runtime = json.loads(path.read_text())
        fable = json.dumps({'model': {'display_name': 'Fable', 'id': None}, 'surface': None}, sort_keys=True)
        runtime['usage']['account0']['windows'].append({'name': fable, 'percent': 100, 'binding': False})
        path.write_text(json.dumps(runtime))
        self.codex_usage(40, 70)

        self.run_bot()

        self.assertEqual(self.entry()['provider'], 'claude')

    def test_a_new_head_picks_the_provider_again_before_posting(self):
        self.heads_after_review = [NEW_HEAD]
        def finish_claude(*args):
            result = self.claude(*args)
            self.weekly = [{'percent': 98}, {'percent': 95}]
            self.answer_switcher()
            self.codex_usage(10, 55)
            return result
        self.run_claude.side_effect = finish_claude

        self.run_bot(auto=True)

        self.assertEqual([review['commit_id'] for review in self.sent], [NEW_HEAD])
        self.assertEqual((self.entry()['provider'], self.entry()['account']), ('codex', 'company'))

    def test_auto_repo_request_is_posted_once_after_checks(self):
        """자동 레포 요청은 초안을 확인한 뒤 리뷰 한 건만 올리고, 리뷰 주소를 기록과 URL 기록에 남긴다."""
        self.run_bot(auto=True)

        entry = self.entry()
        self.assertEqual([review['commit_id'] for review in self.sent], [HEAD])
        self.assertEqual((entry['status'], entry['reviewUrl']), ('posted', REVIEW_URL))
        self.assertEqual(self.url_log.read_text(), REVIEW_URL + '\n')
        self.run_process.assert_not_called()

    def test_installed_requester_policy_posts_chores_from_both_dashboard_senders(self):
        waiting = self.requests.pop(7)
        self.bot('install', '--draft-requester', 'Alice', '--draft-requester', 'Bob')
        for number, sender, repo in ((7, 'ALICE', REPO), (8, 'bob', 'acme/tools'),
                                     (9, 'charlie', 'acme/tools'), (10, None, REPO),
                                     (11, 'alice', REPO), (12, 'Bob', 'acme/tools')):
            self.pulls[number] = pull_request(number, repo=repo)
            self.requests[number] = {**waiting, 'requester': sender}
        self.pulls[7]['title'] = 'fix: revert chore: update dependencies'
        for number in (10, 11, 12):
            self.pulls[number]['title'] = 'chore: update dependencies'
        args = self.register.call_args.args[0]['ProgramArguments'][2:]

        review_bot.main(args)
        review_bot.main(args)

        for number in (7, 8, 10):
            entry = self.entry(number)
            self.assertEqual((entry['mode'], entry['status']), ('draft', 'draft'))
            self.assertEqual(review_bot.read_draft(Path(entry['runDir']))['comments'], self.draft['comments'])
            self.assertTrue(entry['session'])
        for number in (9, 11, 12):
            self.assertEqual((self.entry(number)['mode'], self.entry(number)['status']), ('auto', 'posted'))
        self.assertEqual(self.sent, [{'commit_id': HEAD, **self.draft}] * 3)

    def test_posting_a_chore_keeps_the_critical_comment_verdict(self):
        self.pulls[7]['title'] = 'chore: update dependencies'
        self.draft.update(event='COMMENT', body='수정이 필요합니다.')
        self.result_line = '초안 · COMMENT · CRITICAL 1 · INFO 0'

        self.bot('run', '--draft-requester', 'alice')

        self.assertEqual(self.sent, [{'commit_id': HEAD, **self.draft}])

    def test_chore_renamed_during_review_waits_even_if_the_head_also_changes(self):
        self.pulls[7]['title'] = 'chore: update dependencies'
        self.heads_after_review = [NEW_HEAD]

        def rename_during_review(*args):
            self.pulls[7]['title'] = 'feat: change defaults'
            return self.claude(*args)

        self.run_claude.side_effect = rename_during_review
        self.bot('run', '--draft-requester', 'alice')
        self.bot('run', '--draft-requester', 'alice')

        entry = self.entry()
        self.assertEqual((entry['mode'], entry['status'], entry['title'], entry['head']),
                         ('draft', 'draft', 'feat: change defaults', NEW_HEAD))
        self.assertFalse(self.sent)
        self.run_claude.assert_called_once()

    def test_existing_chore_draft_is_posted_once_after_reviewing_the_current_head(self):
        self.pulls[7]['title'] = 'chore: update dependencies'
        self.run_bot()
        state = self.state()
        state['prs'][f'{REPO}#7'].pop('postingPolicy', None)
        review_bot.save_state(self.state_dir, state)
        self.pulls[7]['headRefOid'] = NEW_HEAD

        self.bot('run', '--draft-requester', 'alice')
        self.bot('run', '--draft-requester', 'alice')

        self.assertEqual([review['commit_id'] for review in self.sent], [NEW_HEAD])
        self.assertEqual(self.entry()['status'], 'posted')

    def test_manual_chore_draft_stays_on_the_dashboard(self):
        self.pulls[7]['title'] = 'chore: update dependencies'
        self.bot('review', '--repo', REPO, '7')

        self.bot('run', '--draft-requester', 'alice')

        self.assertEqual((self.entry()['mode'], self.entry()['status']), ('draft', 'draft'))
        self.assertFalse(self.sent)

    def test_renaming_a_dashboard_request_to_chore_posts_its_current_draft_once(self):
        self.bot('run', '--draft-requester', 'alice')
        self.pulls[7]['title'] = 'chore: refresh locks'

        self.bot('run', '--draft-requester', 'alice')
        self.bot('run', '--draft-requester', 'alice')

        self.assertEqual(self.sent, [{'commit_id': HEAD, **self.draft}])
        self.run_claude.assert_called_once()

    def test_requester_policy_posts_a_critical_review_as_comments_only(self):
        self.draft.update(event='COMMENT', body='수정이 필요합니다.')
        self.result_line = '초안 · COMMENT · CRITICAL 1 · INFO 0'

        self.bot('run', '--draft-requester', 'bob')

        self.assertEqual(self.sent, [{'commit_id': HEAD, **self.draft}])
        self.assertEqual(self.entry()['status'], 'posted')

    def test_unposted_auto_draft_from_a_dashboard_requester_waits_after_reconfiguration(self):
        with mock.patch.object(review_bot, 'submit_review', side_effect=Crash()), self.assertRaises(Crash):
            self.run_bot(auto=True)

        self.bot('run', '--draft-requester', 'alice')
        self.bot('run', '--draft-requester', 'alice')

        self.assertFalse(self.sent)
        self.assertEqual((self.entry()['mode'], self.entry()['status']), ('draft', 'draft'))
        self.assertFalse((Path(self.entry()['runDir']) / 'submission.json').exists())
        self.run_claude.assert_called_once()

    def test_uncertain_submission_from_a_dashboard_requester_only_waits_for_verification(self):
        self.send_failures = [Crash()]
        with self.assertRaises(Crash):
            self.run_bot(auto=True)

        self.bot('run', '--draft-requester', 'alice')
        self.pulls[7]['title'] = 'chore: update dependencies'
        self.bot('run', '--draft-requester', 'alice')

        self.assertEqual(len(self.sent), 1)
        self.assertEqual((self.entry()['mode'], self.entry()['status']), ('draft', 'draft'))
        self.assertTrue((Path(self.entry()['runDir']) / 'submission.json').is_file())

    def test_new_direct_request_during_review_is_routed_to_its_sender_even_in_the_same_second(self):
        def replace_request(*args):
            self.requests[7]['requester'] = 'bob'
            return self.claude(*args)

        self.run_claude.side_effect = replace_request
        self.bot('run', '--draft-requester', 'bob')
        self.bot('run', '--draft-requester', 'bob')

        self.assertFalse(self.sent)
        entry = self.entry()
        self.assertEqual((entry['requester'], entry['status'], entry['mode']), ('bob', 'draft', 'draft'))

    def test_dashboard_requester_gets_a_full_draft_when_requesting_an_already_reviewed_commit(self):
        self.bot('run', '--draft-requester', 'bob')
        self.requests[7] = {'requester': 'bob', 'requested_at': REQUESTED_AGAIN_AT}

        self.bot('run', '--draft-requester', 'bob')

        entry = self.entry()
        self.assertEqual(len(self.sent), 1)
        self.assertEqual((entry['requester'], entry['mode'], entry['status'], entry['since']), ('bob', 'draft', 'draft', None))
        self.assertTrue((Path(entry['runDir']) / 'review.json').is_file())

    def test_recovery_keeps_a_dashboard_rerequest_after_an_older_approval_on_the_same_commit(self):
        self.bot('run', '--draft-requester', 'bob')
        self.requests[7] = {'requester': 'bob', 'requested_at': REQUESTED_AGAIN_AT}
        with mock.patch.object(review_bot, 'finish', side_effect=Crash()), self.assertRaises(Crash):
            self.bot('run', '--draft-requester', 'bob')

        self.bot('run', '--draft-requester', 'bob')

        self.assertEqual(len(self.sent), 1)
        self.assertEqual((self.entry()['requester'], self.entry()['status']), ('bob', 'draft'))

    def test_approval_with_a_critical_finding_is_withheld(self):
        self.result_line = '초안 · APPROVE · CRITICAL 1 · INFO 0'

        self.bot('run', '--draft-requester', 'bob')

        self.assertFalse(self.sent)
        self.assertEqual(self.entry()['status'], 'failed')

    def test_withdrawn_direct_request_cannot_post_even_with_its_request_event_in_history(self):
        pages = self.pull_review_pages(REPO, 7)
        pull = pages[0]['data']['repository']['pullRequest']
        pull['reviewRequests']['nodes'] = [{'requestedReviewer': {}}]
        self.patch('fetch_pull_review_pages', lambda repo, number: pages)

        self.bot('run', '--draft-requester', 'bob')

        self.assertFalse(self.sent)
        self.assertEqual(self.entry()['status'], 'skipped')

    def test_reviewer_on_second_page_can_receive_an_automatic_review(self):
        pages = self.pull_review_pages(REPO, 7)
        other = self.pull_review_pages(REPO, 7)[0]
        other['data']['repository']['pullRequest']['reviewRequests']['nodes'] = [{'requestedReviewer': {'login': 'other'}}]
        self.patch('fetch_pull_review_pages', lambda repo, number: [other, *pages])

        self.bot('run', '--draft-requester', 'bob')

        self.assertEqual(self.sent, [{'commit_id': HEAD, **self.draft}])

    def test_sender_change_on_the_page_containing_the_reviewer_stops_submission(self):
        first = self.pull_review_pages(REPO, 7)[0]
        second = self.pull_review_pages(REPO, 7)[0]
        first['data']['repository']['pullRequest']['reviewRequests']['nodes'] = [{'requestedReviewer': {}}]
        second['data']['repository']['pullRequest']['timelineItems']['nodes'][-1]['actor']['login'] = 'bob'
        self.patch('fetch_pull_review_pages', lambda repo, number: [first, second])

        self.bot('run', '--draft-requester', 'bob')

        self.assertFalse(self.sent)

    def test_review_session_writes_only_its_run_folder_and_has_no_github_write_command(self):
        """모델 세션은 정한 경로만 읽고, 리뷰 폴더 아래에만 쓰고, GitHub에 쓰는 명령을 받지 못한다."""
        self.run_bot(auto=True)

        _, settings, run_dir, _, _ = self.run_claude.call_args.args
        allow = json.loads(settings.read_text())['permissions']['allow']
        readable = [review_bot.rule_path(path) for path in
                    (self.clone, run_dir, review_bot.SIMPLE_DESIGN, review_bot.CLAUDE_HOME)]
        reads = [rule for rule in allow if rule.startswith('Read(')]
        self.assertEqual([rule for rule in allow if rule.startswith(('Edit(', 'Write('))],
                         [f'Edit({review_bot.rule_path(run_dir)}/**)'])
        self.assertEqual([rule for rule in reads if not rule[len('Read('):].startswith(tuple(readable))], [])
        self.assertEqual([rule for rule in allow if rule.startswith('Bash(gh ')
                          and any(f' {option}' in rule for option in review_bot.GH_WRITE_OPTIONS)], [])

    def sources(self):
        claude_mcp = {'servers': {'chat': {'type': 'http', 'url': 'https://chat.example/mcp'}},
                      'tools': ['mcp__chat__search', 'mcp__chat__read_thread']}
        self.source_config.write_text(json.dumps({'allowed_owners': ['acme'], 'claude_mcp': claude_mcp}))
        self.pulls[7]['repository']['visibility'] = 'PRIVATE'
        self.draft['unverified'] = []

    def test_log_tools_require_registered_private_repository_on_both_profiles(self):
        self.sources()
        config = json.loads(self.source_config.read_text())
        config['log_targets'] = {REPO: {'app': 'api', 'namespace': 'widgets', 'url': 'https://logs.example'}}
        self.source_config.write_text(json.dumps(config))
        for company, personal, visibility, enabled in [(10, 60, 'PRIVATE', True), (80, 10, 'PRIVATE', True),
                                                        (10, 60, 'PUBLIC', False)]:
            self.pulls[7]['repository']['visibility'] = visibility
            self.codex_usage(company, personal)
            self.weekly = [{'percent': 99}, {'percent': 30}]
            self.requests[7]['requested_at'] += '1'
            self.run_bot()
            spec = self.run_codex.call_args.args[-1]['review_sources']
            self.assertEqual('count_logs' in spec['tools'], enabled)
            self.assertEqual('read_logs' in spec['tools'], enabled)
            self.assertEqual('--log-repo' in spec['args'], enabled)

    def test_claude_has_masked_log_tool_for_registered_private_repository(self):
        self.sources()
        config = json.loads(self.source_config.read_text())
        config['log_targets'] = {REPO: {'app': 'api', 'namespace': 'widgets', 'url': 'https://logs.example'}}
        self.source_config.write_text(json.dumps(config))
        self.run_bot()
        settings = json.loads(self.run_claude.call_args.args[1].read_text())
        self.assertIn('mcp__review_sources__read_logs', settings['permissions']['allow'])

    def test_every_reviewer_and_account_reads_the_same_sources(self):
        """회사와 개인 계정, Claude와 Codex 모두 같은 원천 서버를 받고, Claude는 읽기 도구만 허용받는다."""
        self.sources()
        for company, personal, claude, expected in [(100, 100, 40, 'claude'), (10, 50, 98, 'company'),
                                                     (60, 5, 98, 'personal')]:
            with self.subTest(reviewer=expected):
                self.codex_usage(company, personal)
                self.weekly = [{'percent': claude}, {'percent': 30}]
                self.requests[7]['requested_at'] += '1'
                self.run_bot()
                if expected == 'claude':
                    _, settings, _, _, servers = self.run_claude.call_args.args
                    allow = json.loads(settings.read_text())['permissions']['allow']
                    self.assertTrue({'mcp__chat__search', 'mcp__chat__read_thread',
                                     'mcp__review_sources__read_file'} <= set(allow))
                else:
                    _, _, _, account, servers = self.run_codex.call_args.args
                    self.assertEqual(account, expected)
                self.assertEqual(servers['review_sources']['args'][1:], ['--owner', 'acme'])
                self.assertEqual(self.entry()['status'], 'draft')

    def test_claude_mcp_config_reuses_saved_logins_only_for_configured_owners(self):
        self.sources()
        servers = review_bot.source_servers(REPO)
        config, tools = review_bot.claude_mcp_config(servers)
        self.assertEqual(set(config['mcpServers']), {'review_sources', 'chat'})
        self.assertIn('mcp__chat__search', tools)
        self.assertEqual(review_bot.source_servers('outside/project'), {})
        self.assertEqual(review_bot.claude_mcp_config({}), ({'mcpServers': {}}, []))

    def test_missing_evidence_fails_with_bounded_retries_and_is_never_posted(self):
        self.sources()
        self.draft['unverified'] = ['contract could not be read']
        for _ in range(4):
            self.run_bot(auto=True)
        self.assertEqual((self.entry()['status'], self.entry()['attempts']), ('failed', review_bot.MAX_ATTEMPTS))
        self.assertIn('contract could not be read', self.entry()['note'])
        self.assertEqual(self.run_claude.call_count, review_bot.MAX_ATTEMPTS)
        self.assertFalse(self.sent)

    def test_verified_finding_with_missing_evidence_is_delivered_once(self):
        self.sources()
        self.draft.update(event='COMMENT', body='The build fails. Production rollout is unverified.',
                          unverified=['Production rollout could not be confirmed.'])
        self.result_line = '초안 · COMMENT · CRITICAL 1 · INFO 0'

        self.run_bot(auto=True)
        self.run_bot(auto=True)

        self.assertEqual(self.sent, [{'commit_id': HEAD, **self.draft}])
        self.assertEqual((self.entry()['status'], self.entry()['critical']), ('posted', 1))
        self.assertEqual(self.run_claude.call_count, 1)

    def test_unverified_comment_without_findings_is_not_posted(self):
        self.sources()
        self.draft.update(event='COMMENT', body='Deployment could not be confirmed.', comments=[],
                          unverified=['Production deployment status unavailable.'])
        self.result_line = '초안 · COMMENT · CRITICAL 0 · INFO 0'

        self.run_bot(auto=True)

        self.assertEqual(self.entry()['status'], 'failed')
        self.assertFalse(self.sent)

    def test_draft_that_read_sources_is_not_auto_posted_to_a_public_repository(self):
        self.sources()
        self.pulls[7]['repository']['visibility'] = 'PUBLIC'
        self.run_bot(auto=True)
        self.assertFalse(self.sent)
        self.assertEqual((self.entry()['status'], self.entry()['mode']), ('draft', 'draft'))

    def test_incremental_diff_commands_are_allowed_in_the_review_session(self):
        """증분 diff 블록(~/.claude/lib/review/diff.md)이 쓰는 파이프 명령을 모델 세션 권한에 둔다."""
        self.run_bot()

        allow = json.loads(self.run_claude.call_args.args[1].read_text())['permissions']['allow']
        self.assertTrue({'Bash(sort -u)', 'Bash(grep -c .)'} <= set(allow))

    def test_request_after_my_review_is_reviewed_from_my_last_reviewed_commit(self):
        """내가 리뷰한 PR에 다시 요청이 오면 클론을 최신화한 뒤 내 마지막 리뷰 커밋부터의 증분으로 리뷰한다."""
        self.my_reviews[(7, HEAD)] = REVIEW_URL
        self.pulls[7]['headRefOid'] = NEW_HEAD

        self.run_bot()

        prompt = self.run_claude.call_args.args[0]
        self.assertIn(f'--draft --since {HEAD}', prompt)
        self.assertEqual(self.git_calls, ['fetch', 'merge-base'])
        self.assertEqual(self.entry()['since'], HEAD)

    def test_force_pushed_pull_request_is_reviewed_in_full(self):
        """내 마지막 리뷰 커밋이 지금 head의 조상이 아니면(강제 push) 처음부터 전체를 리뷰한다."""
        self.my_reviews[(7, HEAD)] = REVIEW_URL
        self.pulls[7]['headRefOid'] = NEW_HEAD
        self.ancestor_code = 1

        self.run_bot()

        self.assertNotIn('--since', self.run_claude.call_args.args[0])
        self.assertIsNone(self.entry()['since'])

    def test_first_review_has_no_incremental_base(self):
        """내가 리뷰한 적 없는 PR은 증분 기준 없이 리뷰한다."""
        self.run_bot()

        self.assertNotIn('--since', self.run_claude.call_args.args[0])
        self.assertEqual(self.git_calls, ['fetch'])

    def test_missing_clone_is_cloned_before_the_review(self):
        """리뷰할 레포의 클론이 없으면 리뷰 전에 받아 둔다."""
        self.clone.rmdir()

        self.run_bot()

        self.assertEqual(self.git_calls, ['clone', 'fetch'])
        self.run_claude.assert_called_once()

    def test_clone_preparation_failure_fails_the_attempt_without_a_review(self):
        """클론을 받거나 최신화하지 못하면 리뷰하지 않고 그 시도를 실패로 적는다."""
        error = subprocess.CalledProcessError(128, ['git', 'fetch'], stderr='fatal: unable to access')
        self.patch('refresh_default_branch', mock.Mock(side_effect=error))

        self.run_bot()

        entry = self.entry()
        self.run_claude.assert_not_called()
        self.assertEqual((entry['status'], entry['attempts']), ('failed', 1))
        self.assertIn('unable to access', entry['note'])

    def test_reviews_wait_while_every_account_is_at_the_weekly_limit(self):
        """두 계정이 모두 주간 90% 이상이면 리뷰를 미루고 대시보드에 한도 대기를 기록한다."""
        self.weekly = [{'percent': 90}, {'percent': 97}]

        self.run_bot()
        self.run_bot()

        quota = self.state()['quota']
        self.run_claude.assert_not_called()
        self.assertEqual((quota['kind'], quota['since']), ('full', '2026-11-26T00:00:00Z'))
        self.run_process.assert_not_called()
        self.assertNotIn(f'{REPO}#7', self.state()['prs'])

    def test_fresh_readings_decide_whether_a_review_may_start(self):
        """새로 읽은 계정 하나라도 여유가 있으면 리뷰하고, 여유를 확인하지 못하면 한도 확인 안 됨으로 미룬다."""
        cases = {
            '89%인 계정이 있으면 리뷰': ([{'percent': 89}, {'percent': 100}], None),
            '초기화 시각이 지난 주간 창은 여유': ([{'percent': 95, 'resets_in': -1}, {'percent': 100}], None),
            '한 계정만 읽혀도 90% 아래면 리뷰': ([{'percent': 50}, {'percent': 100, 'stale': True}], None),
            'stale 계정은 못 읽은 것': ([{'percent': 95}, {'percent': 50, 'stale': True}], 'unknown'),
            '요청보다 오래된 기록은 못 읽은 것': ([{'percent': 95}, {'percent': 50, 'age': 60}], 'unknown'),
            '계정 기록이 하나뿐': ([{'percent': 95}], 'unknown'),
        }
        for name, (weekly, kind) in cases.items():
            with self.subTest(name), mock.patch.object(self, 'weekly', weekly):
                self.run_claude.reset_mock()
                for leftover in (self.state_dir / 'state.json', self.switcher / 'runtime.json'):
                    leftover.unlink(missing_ok=True)

                self.run_bot()

                self.assertEqual(self.run_claude.called, kind is None)
                self.assertEqual((self.state()['quota'] or {}).get('kind'), kind)

    def test_reading_from_the_last_twenty_seconds_is_used_without_a_new_request(self):
        """전환기가 20초 안에 읽은 값이 있으면 읽기 요청 파일을 쓰지 않고 그 값으로 판단한다."""
        self.switcher_answers = False
        self.answer_switcher(age=5)

        self.run_bot()

        self.assertFalse((self.switcher / 'usage_request.json').exists())
        self.run_claude.assert_called_once()

    def test_switcher_that_does_not_answer_in_twenty_seconds_defers_the_review(self):
        """전환기 응답이 늦어지면 첫 대기 시각을 대시보드에 유지한다."""
        self.switcher_answers = False

        self.run_bot()
        self.now += datetime.timedelta(hours=2)
        self.run_bot()

        quota = self.state()['quota']
        self.run_claude.assert_not_called()
        self.run_process.assert_not_called()
        self.assertEqual((quota['kind'], quota['since']), ('unknown', '2026-11-26T00:00:20Z'))

    def test_halted_switcher_is_not_asked_and_defers_the_review(self):
        """계정 전환기가 멈춰 있으면(halt.json) 읽기를 요청하지 않고 리뷰를 미룬다."""
        (self.switcher / 'halt.json').write_text(json.dumps({'reason': 'keychain'}))

        self.run_bot()

        self.assertFalse((self.switcher / 'usage_request.json').exists())
        self.run_claude.assert_not_called()
        self.assertEqual(self.state()['quota']['kind'], 'unknown')

    def test_quota_kind_change_restarts_the_wait(self):
        """미루는 이유가 바뀌면(한도 대기에서 확인 안 됨으로) 그 시각부터 다시 센다."""
        self.weekly = [{'percent': 95}, {'percent': 99}]
        self.run_bot()
        self.now += datetime.timedelta(hours=2)
        self.switcher_answers = False

        self.run_bot()

        quota = self.state()['quota']
        self.assertEqual((quota['kind'], quota['since']), ('unknown', '2026-11-26T02:00:20Z'))

    def test_run_with_nothing_to_review_clears_the_wait(self):
        """미룰 리뷰가 없는 실행은 한도 기록을 지운다."""
        self.weekly = [{'percent': 95}, {'percent': 99}]
        self.run_bot()
        self.requests = {}
        self.now += datetime.timedelta(minutes=10)

        self.run_bot()

        self.assertIsNone(self.state()['quota'])

    def test_posting_again_needs_no_quota_and_a_manual_review_selects_a_provider(self):
        self.send_failures = [Crash()]
        with self.assertRaises(Crash):
            self.run_bot(auto=True)
        (self.switcher / 'runtime.json').unlink()
        self.switcher_answers = False

        self.run_bot(auto=True)
        self.assertFalse((self.switcher / 'usage_request.json').exists())
        self.codex_usage(30, 60)
        self.bot('review', '--repo', REPO, '7')

        self.assertFalse((self.switcher / 'usage_request.json').exists())
        self.assertEqual(self.entry()['mode'], 'draft')
        self.assertEqual(self.entry()['provider'], 'codex')
        self.run_claude.assert_called_once()

    def test_running_record_lives_while_reviewing_and_codex_is_cleaned_after_every_run(self):
        """리뷰 중에는 running이 있고 끝나면 지워지며, 성공과 실패와 시간 초과 모두 끝에 Codex를 정리한다."""
        results = [review_bot.ReviewRun(None, '', ()), review_bot.ReviewRun(1, '', ())]
        seen = []
        self.run_claude.side_effect = lambda *args: (seen.append(self.state())
                                                     or results.pop(0))

        self.run_bot()
        self.run_bot()

        worktree = str(self.clone / '.claude/worktrees/review-7')
        self.assertEqual([run['worktree'] for state in seen for run in state['running']], [worktree, worktree])
        for state in seen:
            self.assertEqual(state['activeRequests'][f'{REPO}#7'], {'request': REQUESTED_AT, 'requester': 'alice'})
        self.assertEqual(self.state()['activeRequests'], {})
        self.assertEqual(self.state()['running'], [])
        self.assertEqual([call.args[0] for call in self.end_codex.call_args_list], [Path(worktree), Path(worktree)])

    def test_closed_pull_request_is_recorded_without_posting(self):
        """리뷰하는 사이 PR이 닫히면 올리지 않고 closed로 적는다."""
        self.pulls[7]['state'] = 'MERGED'

        self.run_bot(auto=True)

        self.assertEqual(self.sent, [])
        self.assertEqual(self.entry()['status'], 'closed')

    def test_new_commit_before_posting_is_reviewed_once_more_and_posted(self):
        """올리기 직전에 head가 바뀌었으면 새 head로 한 번 다시 리뷰해 그 초안을 올린다."""
        self.heads_after_review = [NEW_HEAD]

        self.run_bot(auto=True)

        self.assertEqual(self.run_claude.call_count, 2)
        self.assertEqual([review['commit_id'] for review in self.sent], [NEW_HEAD])
        self.assertEqual(self.entry()['status'], 'posted')

    def test_review_again_before_posting_waits_when_quota_runs_out(self):
        """올리기 직전에 head가 바뀌어 다시 리뷰할 때도 한도를 먼저 보고, 막히면 다시 리뷰하지 않고 다음 실행으로 미룬다."""
        self.heads_after_review = [NEW_HEAD]
        self.answer_switcher()
        self.patch('check_quota', mock.Mock(side_effect=[(review_bot.Reviewer('claude', 'company'), None), (None, ('full', 'quota'))]))

        self.run_bot(auto=True)

        entry = self.entry()
        self.assertEqual(self.run_claude.call_count, 1)
        self.assertEqual(self.sent, [])
        self.assertEqual((entry['status'], entry['mode'], entry['head']), ('draft', 'auto', NEW_HEAD))
        self.assertEqual(self.state()['quota']['kind'], 'full')

    def test_commits_arriving_again_after_the_second_review_leave_a_draft_for_the_user(self):
        """다시 리뷰한 뒤에도 head가 또 바뀌면 올리지 않고 사람이 세션에서 볼 초안으로 남긴다."""
        self.heads_after_review = [NEW_HEAD, 'c' * 40]

        self.run_bot(auto=True)
        self.pulls[7]['title'] = 'chore: update dependencies'
        self.bot('run', '--draft-requester', 'alice')

        entry = self.entry()
        self.assertEqual(self.sent, [])
        self.assertEqual((entry['status'], entry['mode'], entry['sha']), ('draft', 'draft', NEW_HEAD))

    def test_draft_with_a_secret_is_not_posted(self):
        """초안에 토큰 꼴 문자열이 있으면 게시 실패 사유를 기록한다."""
        self.draft['body'] = '키가 보입니다 AKIA' + 'A' * 16

        self.run_bot(auto=True)

        self.assertEqual(self.sent, [])
        self.assertEqual(self.entry()['status'], 'failed')
        self.assertIn('비밀값', self.entry()['note'])

    def test_line_not_found_rejection_moves_line_comments_into_the_body(self):
        """줄을 찾지 못했다는 422면 줄 코멘트를 본문 끝으로 옮겨 한 번 더 보내 올린다."""
        self.send_failures = [review_bot.ReviewRejected(422, '{"errors":["Line could not be resolved"]}')]

        self.run_bot(auto=True)

        self.assertEqual(len(self.sent), 2)
        self.assertEqual(self.sent[1]['comments'], [])
        self.assertIn('`app.py:3` 이름을 바꾸면 좋겠습니다.', self.sent[1]['body'])
        self.assertEqual(self.entry()['status'], 'posted')

    def test_other_rejection_is_recorded_as_a_failure_with_its_message(self):
        """그 밖의 게시 거절은 응답 메시지와 함께 실패로 기록한다."""
        self.send_failures = [review_bot.ReviewRejected(403, '{"message":"Resource not accessible"}')]

        self.run_bot(auto=True)

        entry = self.entry()
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(entry['status'], 'failed')
        self.assertIn('Resource not accessible', entry['note'])
        self.run_process.assert_not_called()

    def test_review_fails_when_its_result_does_not_match_a_valid_draft(self):
        """결과 줄이 없거나, review.json이 없거나 꼴이 다르거나, 둘의 event가 다르면 그 리뷰는 실패다."""
        left_side = [{'path': 'app.py', 'line': 3, 'side': 'LEFT', 'body': '왼쪽 줄'}]
        cases = {
            '결과 줄 없음': {'result_line': '리뷰를 마쳤습니다'},
            'review.json 없음': {'writes_draft': False},
            'review.json 꼴이 다름': {'draft': {**self.draft, 'comments': left_side}},
            'event가 다름': {'result_line': '초안 · COMMENT · CRITICAL 1 · INFO 0'},
        }
        for name, change in cases.items():
            with self.subTest(name), mock.patch.multiple(self, **change):
                self.bot('review', '--repo', REPO, '7')

                self.assertEqual(self.entry()['status'], 'failed')

    def test_run_that_died_after_posting_is_recorded_as_posted_by_the_next_run(self):
        """올린 뒤 기록하기 전에 죽은 실행은 다음 실행이 GitHub의 내 리뷰로 posted와 리뷰 주소를 채운다."""
        self.crashes_after_post = True
        with self.assertRaises(Crash):
            self.run_bot(auto=True)
        self.requests = {}

        self.run_bot(auto=True)

        entry = self.entry()
        self.assertEqual(len(self.sent), 1)
        self.assertEqual((entry['status'], entry['reviewUrl']), ('posted', REVIEW_URL))
        self.assertEqual(self.url_log.read_text(), REVIEW_URL + '\n')
        self.assertEqual(self.state()['running'], [])
        self.assertEqual(self.end_codex.call_count, 2)

    def test_auto_draft_left_before_posting_is_posted_by_the_next_run_without_reviewing_again(self):
        """올리기 전에 죽어 남은 자동 레포 초안은 다음 실행이 다시 리뷰하지 않고 올리기만 한다."""
        self.send_failures = [Crash()]
        with self.assertRaises(Crash):
            self.run_bot(auto=True)

        self.run_bot(auto=True)

        self.assertEqual(self.run_claude.call_count, 1)
        self.assertEqual(list(self.my_reviews), [(7, HEAD)])
        self.assertEqual(self.entry()['status'], 'posted')

    def test_same_commit_request_after_my_review_is_recorded_as_skipped(self):
        self.run_bot(auto=True)
        self.requests[7]['requested_at'] = REQUESTED_AGAIN_AT

        self.run_bot(auto=True)
        self.run_bot(auto=True)

        self.assertEqual(self.run_claude.call_count, 1)
        self.assertEqual(self.entry()['status'], 'skipped')

    def test_log_outage_waits_for_probe_before_spending_another_review(self):
        self.sources()
        config = json.loads(self.source_config.read_text())
        config['log_targets'] = {REPO: {'app': 'api', 'namespace': 'widgets', 'url': 'https://logs.example'}}
        self.source_config.write_text(json.dumps(config))
        self.run_claude.side_effect = lambda *args: review_bot.ReviewRun(0, '', (), error='LOKI_CONNECTION_UNAVAILABLE')
        self.run_bot()
        self.run_claude.side_effect = self.claude
        with mock.patch.object(review_bot.review_sources, 'log_ready', side_effect=[False, True]):
            self.run_bot()
            self.assertEqual(self.run_claude.call_count, 1)
            self.run_bot()
        self.assertEqual((self.entry()['status'], self.entry()['attempts']), ('draft', 1))

    def test_connection_outage_preserves_attempts_and_resumes(self):
        self.run_claude.side_effect = lambda *args: review_bot.ReviewRun(1, 'API Error: connection_failed (ENOTFOUND)', ())
        for _ in range(3):
            self.run_bot()
            self.assertEqual((self.entry()['status'], self.entry()['attempts']), ('waiting', 0))
        self.run_claude.side_effect = self.claude
        self.run_bot()
        self.assertEqual((self.entry()['status'], self.entry()['attempts']), ('draft', 1))

    def test_failed_review_is_retried_up_to_the_limit_and_again_on_a_new_request(self):
        """실패한 리뷰는 같은 요청에서 정한 횟수까지만 다시 하고, 다시 요청이 오면 처음부터 다시 한다."""
        self.writes_draft = False

        for _ in range(review_bot.MAX_ATTEMPTS + 1):
            self.run_bot()
        calls_on_first_request = self.run_claude.call_count
        self.requests[7]['requested_at'] = REQUESTED_AGAIN_AT
        self.run_bot()

        entry = self.entry()
        self.assertEqual(calls_on_first_request, review_bot.MAX_ATTEMPTS)
        self.assertEqual(self.run_claude.call_count, review_bot.MAX_ATTEMPTS + 1)
        self.assertEqual((entry['request'], entry['status'], entry['attempts']), (REQUESTED_AGAIN_AT, 'failed', 1))

    def test_explicit_requester_filter_skips_other_senders(self):
        """정한 사람이 아닌 사람이 보낸 요청은 리뷰하지 않고 기록도 남기지 않는다."""
        self.pulls[8] = pull_request(8)
        self.requests[8] = {'requester': 'bob', 'requested_at': REQUESTED_AT}

        self.bot('run', '--requester', 'alice')

        self.assertEqual(list(self.state()['prs']), [f'{REPO}#7'])
        self.assertEqual(self.entry(7)['status'], 'draft')

    def test_search_result_without_a_direct_request_to_me_is_skipped(self):
        pages = self.search_pages()
        events = pages[0]['data']['search']['nodes'][0]['timelineItems']['nodes']
        events[-1]['requestedReviewer'] = {'login': 'another-reviewer'}
        self.fetch_pages.side_effect = lambda: pages

        self.bot('install')
        self.run_bot()

        self.run_claude.assert_not_called()
        self.assertEqual(self.state()['prs'], {})

    def test_new_commit_on_the_same_request_only_updates_the_head(self):
        """같은 요청에 새 커밋만 오면 다시 리뷰하지 않고 head만 갱신해, 초안이 옛 커밋을 보았다는 것을 남긴다."""
        self.run_bot()
        self.pulls[7]['headRefOid'] = NEW_HEAD

        self.run_bot()

        entry = self.entry()
        self.assertEqual(self.run_claude.call_count, 1)
        self.assertEqual((entry['status'], entry['sha'], entry['head']), ('draft', HEAD, NEW_HEAD))

    def test_request_sent_again_is_reviewed_again(self):
        """같은 PR에 새 시각의 요청이 오면 다시 리뷰한다."""
        self.run_bot()
        self.pulls[7]['headRefOid'] = NEW_HEAD
        self.requests[7]['requested_at'] = REQUESTED_AGAIN_AT

        self.run_bot()

        entry = self.entry()
        self.assertEqual(self.run_claude.call_count, 2)
        self.assertEqual((entry['request'], entry['sha']), (REQUESTED_AGAIN_AT, NEW_HEAD))

    def test_fork_pull_request_is_left_for_a_manual_review(self):
        """fork PR은 리뷰 worktree에 head를 받을 수 없어 대시보드에 사유를 기록한다."""
        self.requests[7]['fork'] = True

        self.run_bot()
        self.run_bot()

        self.run_claude.assert_not_called()
        self.assertEqual(self.entry()['status'], 'skipped')
        self.assertIn('fork', self.entry()['note'])

    def test_requests_on_every_search_page_are_handled(self):
        """검색 결과가 여러 페이지로 나뉘어도 모든 페이지의 요청을 처리한다."""
        self.pulls[8] = pull_request(8)
        self.requests[8] = {'requester': 'bob', 'requested_at': REQUESTED_AT}
        self.page_size = 1

        self.run_bot()

        self.assertEqual(self.run_claude.call_count, 2)
        self.assertEqual(sorted(self.state()['prs']), [f'{REPO}#7', f'{REPO}#8'])

    def test_same_request_on_two_search_pages_is_reviewed_and_posted_once(self):
        self.fetch_pages.side_effect = lambda: self.search_pages() * 2
        self.run_bot(auto=True)
        self.assertEqual(len(self.sent), 1)
        self.run_claude.assert_called_once()

    def test_draft_for_a_different_commit_is_not_posted(self):
        self.draft['commit_id'] = NEW_HEAD
        self.run_bot(auto=True)
        self.assertEqual(self.entry()['status'], 'failed')
        self.assertFalse(self.sent)

    def test_recovery_cleans_each_interrupted_session_and_accepts_the_old_single_run(self):
        self.state_dir.mkdir(exist_ok=True)
        self.requests.clear()
        first = {'key': f'{REPO}#7', 'session': 'first', 'worktree': str(self.clone / '7')}
        second = {'key': f'{REPO}#8', 'session': 'second', 'worktree': str(self.clone / '8')}
        for saved, sessions in [(first, ['first']), ([first, second], ['first', 'second'])]:
            with self.subTest(sessions=sessions):
                self.end_codex.reset_mock()
                (self.state_dir / 'state.json').write_text(json.dumps({'running': saved}))
                self.run_bot()
                self.assertEqual([c.args[1] for c in self.end_codex.call_args_list], sessions)
                self.assertEqual(self.state()['running'], [])

    def test_saturated_quota_keeps_the_remaining_requests_queued(self):
        for number in (8, 9):
            self.pulls[number] = pull_request(number)
            self.requests[number] = {'requester': 'alice', 'requested_at': REQUESTED_AT}
        self.answer_switcher()
        self.patch('check_quota', mock.Mock(side_effect=[(review_bot.Reviewer('claude', 'company'), None), (None, ('full', 'quota'))]))
        self.run_bot()
        self.run_claude.assert_called_once()
        self.assertEqual(self.state()['queued'], [f'{REPO}#8', f'{REPO}#9'])
        self.assertEqual(self.state()['activeRequests'], {
            f'{REPO}#{number}': {'request': REQUESTED_AT, 'requester': 'alice'} for number in (8, 9)})
        self.assertEqual(self.state()['quota']['kind'], 'full')

    def test_two_reviews_run_together_and_the_third_uses_the_first_free_slot(self):
        for number in (8, 9):
            self.pulls[number] = pull_request(number)
            self.requests[number] = {'requester': 'alice', 'requested_at': REQUESTED_AT}
        first, paired, third = threading.Event(), threading.Event(), threading.Event()
        snapshots = {}

        def run(prompt, settings, folder, session, servers=None):
            number = int(folder.name.split('-')[1])
            if number == 7:
                first.set()
                if not paired.wait(3):
                    raise AssertionError('the second review did not start')
            elif number == 8:
                self.assertTrue(first.wait(3))
                snapshots['first'] = self.state()['running']
                paired.set()
                if not third.wait(3):
                    raise AssertionError('the third review did not start in the free slot')
            else:
                snapshots['next'] = self.state()['running']
                third.set()
            return review_bot.ReviewRun(1, '', ())

        self.run_claude.side_effect = run
        self.run_bot()
        self.assertEqual({r['key'] for r in snapshots['first']}, {f'{REPO}#7', f'{REPO}#8'})
        self.assertEqual({r['key'] for r in snapshots['next']}, {f'{REPO}#8', f'{REPO}#9'})
        self.assertEqual(len(self.state()['prs']), 3)
        self.assertFalse(self.state()['running'])

    def test_new_request_discovered_while_a_long_review_runs_uses_the_free_slot(self):
        self.patch('INTERVAL_SECONDS', 0.05)
        wait_for_second = threading.Event()
        def run(prompt, settings, folder, session, servers=None):
            if folder.name.startswith('widgets-7-'):
                self.pulls[8] = pull_request(8)
                self.requests[8] = {'requester': 'alice', 'requested_at': REQUESTED_AT}
                self.assertTrue(wait_for_second.wait(2), 'new request waited for the first review to end')
            else:
                wait_for_second.set()
            return review_bot.ReviewRun(1, '', ())

        self.run_claude.side_effect = run
        self.run_bot()
        self.assertEqual(set(self.state()['prs']), {f'{REPO}#7', f'{REPO}#8'})

    def test_failed_request_lookup_leaves_the_records_unchanged(self):
        """요청 조회가 실패하면(응답의 errors 포함) 그 실행은 기록을 바꾸거나 지우지 않는다."""
        self.run_bot()
        before = self.state()['prs']
        self.now = NOW + datetime.timedelta(days=30)
        self.fetch_pages.side_effect = subprocess.CalledProcessError(1, ['gh'], stderr='gh: Something went wrong')

        self.run_bot()

        self.assertEqual(self.state()['prs'], before)
        self.assertEqual(self.state()['poll_failures'], 1)

    def test_records_gone_from_the_request_list_for_seven_days_are_removed(self):
        """요청 목록에 없고 마지막 기록이 7일 지난 기록은 지우고, 7일이 안 된 기록은 둔다."""
        self.run_bot(auto=True)
        state = self.state()
        state['prs'][f'{REPO}#7']['verifiedAt'] = review_bot.now_utc()
        review_bot.save_state(self.state_dir, state)
        self.now = NOW + datetime.timedelta(days=3)
        self.pulls[8] = pull_request(8)
        self.requests = {8: {'requester': 'bob', 'requested_at': REQUESTED_AT}}
        self.run_bot()
        self.requests = {}
        self.now = NOW + datetime.timedelta(days=8)

        self.run_bot()

        self.assertEqual(list(self.state()['prs']), [f'{REPO}#8'])

    def test_review_remains_until_github_confirms_the_exact_selected_comments(self):
        self.run_bot()
        run = Path(self.entry()['runDir'])
        plan = json.loads((run / 'review.json').read_text())
        (run / 'submission.json').write_text(json.dumps(plan))
        self.requests = {}
        self.remote_reviews = [{'id': 11, 'html_url': REVIEW_URL, 'commit_id': HEAD, 'user': {'login': 'me'},
                                'state': 'APPROVED', 'submitted_at': review_bot.now_utc(), 'body': 'LGTM!'}]
        self.now += datetime.timedelta(days=9)

        self.run_bot()
        self.assertFalse(self.entry().get('verifiedAt'))
        self.remote_comments = [{**plan['comments'][0], 'pull_request_review_id': 11, 'line': 4},
                                {**plan['comments'][0], 'pull_request_review_id': 12}]
        self.run_bot()
        self.assertFalse(self.entry().get('verifiedAt'))
        self.remote_comments = [{**plan['comments'][0], 'pull_request_review_id': 11, 'line': 6, 'original_line': 3}]
        self.run_bot()
        self.assertTrue(self.entry()['verifiedAt'])
        self.assertEqual(self.entry()['reviewUrl'], REVIEW_URL)

    def test_approve_only_requires_a_submitted_approval_by_me_on_the_selected_commit(self):
        self.run_bot()
        run = Path(self.entry()['runDir'])
        plan = json.loads((run / 'review.json').read_text())
        (run / 'submission.json').write_text(json.dumps({**plan, 'comments': [], 'body': ''}))
        approved = {'id': 11, 'html_url': REVIEW_URL, 'commit_id': HEAD, 'user': {'login': 'me'},
                    'state': 'APPROVED', 'submitted_at': review_bot.now_utc(), 'body': ''}
        for change in ({'user': {'login': 'other'}}, {'state': 'PENDING'}, {'commit_id': NEW_HEAD},
                       {'submitted_at': None}, {'submitted_at': '2020-01-01T00:00:00Z'}):
            self.remote_reviews = [{**approved, **change}]
            self.run_bot()
            self.assertFalse(self.entry().get('verifiedAt'))
        self.remote_reviews = [approved]
        self.run_bot()
        self.assertTrue(self.entry()['verifiedAt'])
        self.assertEqual(len(json.loads((run / 'review.json').read_text())['comments']), 1)

    def test_my_approval_on_any_commit_after_the_request_settles_a_draft(self):
        self.draft = {**self.draft, 'event': 'COMMENT'}
        self.result_line = '초안 · COMMENT · CRITICAL 1 · INFO 0'
        self.run_bot()
        approved = {'id': 11, 'html_url': REVIEW_URL, 'commit_id': NEW_HEAD, 'user': {'login': 'me'},
                    'state': 'APPROVED', 'submitted_at': review_bot.now_utc(), 'body': '수정 확인했습니다.'}
        for change in ({'user': {'login': 'other'}}, {'state': 'COMMENTED'}, {'submitted_at': '2020-01-01T00:00:00Z'}):
            self.remote_reviews = [{**approved, **change}]
            self.run_bot()
            self.assertFalse(self.entry().get('verifiedAt'))
        self.remote_reviews = [approved]

        self.run_bot()

        entry = self.entry()
        self.assertEqual((entry['status'], entry['event'], entry['reviewUrl']), ('posted', 'APPROVE', REVIEW_URL))
        self.assertTrue(entry['verifiedAt'])

    def test_draft_of_a_closed_pull_request_is_closed_and_not_read_again(self):
        self.run_bot()
        views = self.patch('view_pull_request', mock.Mock(side_effect=lambda repo, number: dict(self.pulls[number])))
        self.run_bot()
        self.assertEqual(self.entry()['status'], 'draft')
        self.pulls[7]['state'] = 'MERGED'

        self.run_bot()
        self.run_bot()

        self.assertEqual((self.entry()['status'], self.entry()['note']), ('closed', 'PR MERGED'))
        self.assertEqual(views.call_count, 2)

    def test_failed_review_finishes_after_manual_approval_or_merge(self):
        self.writes_draft = False
        self.run_bot()
        self.assertEqual(self.entry()['status'], 'failed')
        self.remote_reviews = [{'id': 11, 'html_url': REVIEW_URL, 'commit_id': NEW_HEAD, 'user': {'login': 'me'},
                                'state': 'APPROVED', 'submitted_at': review_bot.now_utc(), 'body': ''}]
        self.run_bot()
        self.assertEqual((self.entry()['status'], self.entry()['reviewUrl']), ('posted', REVIEW_URL))
        self.requests[7]['requested_at'] = REQUESTED_AGAIN_AT
        self.remote_reviews = []
        self.run_bot()
        self.assertEqual(self.entry()['status'], 'failed')
        self.pulls[7]['state'] = 'MERGED'
        self.run_bot()
        self.assertEqual(self.entry()['status'], 'closed')

    def test_closed_pull_request_keeps_a_draft_whose_submission_waits_for_verification(self):
        self.run_bot()
        run = Path(self.entry()['runDir'])
        (run / 'submission.json').write_text((run / 'review.json').read_text())
        self.pulls[7]['state'] = 'MERGED'

        self.run_bot()

        self.assertEqual(self.entry()['status'], 'draft')

    def test_verify_command_checks_only_the_chosen_comment_and_the_returned_review_id(self):
        self.run_bot()
        run = Path(self.entry()['runDir'])
        plan = json.loads((run / 'review.json').read_text())
        original = plan['comments'][0]
        selected = {**original, 'line': 5, 'body': '선택한 의견'}
        (run / 'review.json').write_text(json.dumps({**plan, 'comments': [original, selected]}))
        (run / 'submission.json').write_text(json.dumps({**plan, 'comments': [selected]}))
        (run / 'posted.json').write_text(json.dumps({'id': 11, 'html_url': REVIEW_URL}))
        review = {'id': 12, 'html_url': REVIEW_URL + '2', 'commit_id': HEAD, 'user': {'login': 'me'},
                  'state': 'APPROVED', 'submitted_at': review_bot.now_utc(), 'body': 'LGTM!'}
        self.remote_reviews = [review]
        self.remote_comments = [{**selected, 'pull_request_review_id': 12}]
        command = ('verify', '--repo', REPO, '--run-dir', str(run), '7')
        self.assertEqual(self.bot(*command), 1)
        self.remote_reviews.append({**review, 'id': 11, 'html_url': REVIEW_URL})
        self.remote_comments.append({**selected, 'pull_request_review_id': 11})
        self.assertEqual(self.bot(*command), 0)
        self.assertTrue(self.entry()['verifiedAt'])
        self.assertEqual(self.sent, [])

    def test_poll_records_the_event_actually_posted_and_logs_its_url_once(self):
        self.run_bot()
        run = Path(self.entry()['runDir'])
        plan = {**review_bot.read_draft(run), 'event': 'COMMENT', 'body': '확인 부탁드립니다.', 'comments': []}
        review_bot.write_json(run / 'submission.json', plan)
        self.remote_reviews = [{'id': 11, 'html_url': REVIEW_URL, 'commit_id': HEAD, 'user': {'login': 'me'},
                                'state': 'COMMENTED', 'submitted_at': review_bot.now_utc(), 'body': plan['body']}]
        self.run_bot()
        self.assertEqual(self.entry()['event'], 'COMMENT')
        self.bot('verify', '--repo', REPO, '--run-dir', str(run), '7')
        self.assertEqual(self.url_log.read_text(), REVIEW_URL + '\n')

    def test_first_install_skips_waiting_requests_and_reinstall_keeps_records(self):
        """처음 설치할 때 기다리던 요청은 리뷰하지 않고, 다시 설치하면 그사이 온 요청도 그대로 리뷰한다."""
        self.bot('install')
        self.run_bot()
        self.pulls[8] = pull_request(8)
        self.requests[8] = {'requester': 'alice', 'requested_at': REQUESTED_AGAIN_AT}
        self.bot('install')

        self.run_bot()

        self.assertEqual(self.entry(7)['status'], 'skipped')
        self.assertEqual(self.entry(8)['status'], 'draft')
        self.assertEqual(self.run_claude.call_count, 1)
        self.assertEqual(self.register.call_count, 2)

    def test_reinstall_without_requester_filter_reviews_pending_requests_from_any_sender(self):
        self.requests[7]['requester'] = 'bob'
        self.pulls[8] = pull_request(8)
        self.requests[8] = {'requester': 'charlie', 'requested_at': REQUESTED_AGAIN_AT}
        self.bot('install', '--requester', 'alice')

        self.bot('install')
        launch_args = self.register.call_args.args[0]['ProgramArguments']
        review_bot.main(launch_args[2:])

        self.assertEqual((self.entry(7)['requester'], self.entry(7)['status']), ('bob', 'draft'))
        self.assertEqual((self.entry(8)['requester'], self.entry(8)['status']), ('charlie', 'draft'))

    def test_first_install_removes_records_from_the_old_commit_based_bot(self):
        """처음 설치할 때 요청 시각이 없는 옛 꼴 기록을 지운다."""
        self.state_dir.mkdir(parents=True)
        old = {'prs': {f'{REPO}#1': {'sha': HEAD, 'status': 'skipped', 'attempts': 0, 'note': '설치 전부터 대기',
                                     'at': '2026-11-24T11:47:00'}}, 'poll_failures': 0}
        (self.state_dir / 'state.json').write_text(json.dumps(old))

        self.bot('install', '--requester', 'alice')

        self.assertNotIn(f'{REPO}#1', self.state()['prs'])

    def test_manual_review_settles_the_waiting_request(self):
        """손수 리뷰한 PR은 그때 기다리던 요청 시각을 적어, 다음 실행이 같은 요청을 다시 리뷰하지 않는다."""
        self.bot('review', '--repo', REPO, '7')

        self.run_bot()

        self.assertEqual(self.run_claude.call_count, 1)
        self.assertEqual(self.entry()['request'], REQUESTED_AT)

    def test_run_reviews_nothing_while_another_run_holds_the_lock(self):
        """다른 실행이 잠금을 잡고 있으면 리뷰하지 않고 끝난다."""
        self.state_dir.mkdir(parents=True)

        with (self.state_dir / 'lock').open('w') as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            self.run_bot()

        self.run_claude.assert_not_called()

    def test_reinstall_applies_its_policy_after_the_current_run_releases_the_lock(self):
        self.bot('install')
        self.register.reset_mock()
        flock, attempted = fcntl.flock, threading.Event()

        def acquire(handle, operation):
            attempted.set()
            return flock(handle, operation)

        with review_bot.hold_lock(self.state_dir):
            with mock.patch.object(fcntl, 'flock', side_effect=acquire):
                worker = threading.Thread(target=self.bot, args=('install', '--draft-requester', 'alice'))
                worker.start()
                self.assertTrue(attempted.wait(2))
                self.register.assert_not_called()
        worker.join(2)

        self.assertFalse(worker.is_alive())
        self.assertEqual(self.register.call_args.args[0]['ProgramArguments'][-2:], ['--draft-requester', 'alice'])

    def test_consecutive_github_lookup_failures_are_recorded_without_a_desktop_notification(self):
        self.fetch_pages.side_effect = subprocess.CalledProcessError(1, ['gh'], stderr='HTTP 401: Bad credentials')

        for _ in range(4):
            self.run_bot()

        self.assertEqual(self.state()['poll_failures'], 4)
        self.run_process.assert_not_called()


class ClaudeReviewTest(unittest.TestCase):
    def test_review_launches_opus_5_5_with_xhigh_effort(self):
        with tempfile.TemporaryDirectory() as temp, mock.patch.object(subprocess, 'run') as run:
            directory = Path(temp)
            review_bot.run_claude('review', directory / 'settings.json', directory, 'session')

        command = run.call_args.args[0]
        self.assertEqual(command[command.index('--model') + 1], 'claude-opus-5-5')
        self.assertEqual(command[command.index('--effort') + 1], 'xhigh')

    def test_connected_tools_load_only_when_the_reviewer_searches_for_them(self):
        with tempfile.TemporaryDirectory() as temp, mock.patch.object(subprocess, 'run') as run:
            directory = Path(temp)
            review_bot.run_claude('review', directory / 'settings.json', directory, 'session')
        command = run.call_args.args[0]
        # ToolSearch가 빠지면 Claude Code가 연결한 도구의 설명서를 모든 요청에 싣는다.
        self.assertIn('ToolSearch', command[command.index('--tools') + 1].split(','))


class CodexReviewTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.repo, self.run_dir = self.root / 'repo', self.root / 'run'
        self.repo.mkdir()
        self.run_dir.mkdir()
        self.git('init', '-q')
        (self.repo / 'price.py').write_text('rate = 1\n')
        (self.repo / '.env.local').write_text('fixture only\n')
        self.git('add', '.')
        self.git('commit', '-qm', 'base')
        self.base = self.git('rev-parse', 'HEAD')
        (self.repo / 'price.py').write_text('rate = 2\n')
        self.git('commit', '-qam', 'change')
        self.head = self.git('rev-parse', 'HEAD')
        self.request = {'repo': REPO, 'number': 7, 'url': f'https://github.com/{REPO}/pull/7', 'head': self.head}

    def git(self, *args):
        return subprocess.run(['/usr/bin/git', '-c', 'core.hooksPath=/dev/null', '-c', 'user.name=Example',
                               '-c', 'user.email=example@example.invalid', '-c', 'commit.gpgSign=false',
                               '-C', str(self.repo), *args], capture_output=True, text=True, check=True).stdout.strip()

    def test_a_pr_file_named_like_a_token_stays_in_the_review(self):
        (self.repo / 'token.py').write_text('ttl = 60\n')
        self.git('add', 'token.py')
        self.git('commit', '-qm', 'token')
        head = self.git('rev-parse', 'HEAD')

        review_bot.prepare_codex_diff(self.repo, self.base, head, None, self.run_dir / 'review.diff')

        self.assertIn('+ttl = 60', (self.run_dir / 'review.diff').read_text())

    def test_a_rule_folder_that_holds_a_secret_file_is_opened_to_neither_reviewer(self):
        home, rules = self.root / 'claude', self.root / 'rules'
        for folder in ('lib', 'skills'):
            (home / folder).mkdir(parents=True)
        for name, file in (('guide', 'index.md'), ('tool', '.env'), ('keys', 'nested/API_Token.txt'),
                           ('login', 'auth.json')):
            (rules / name / file).parent.mkdir(parents=True)
            (rules / name / file).write_text('fixture only\n')
            (rules / name / 'index.md').write_text('rule\n')
            (home / 'lib' / name).symlink_to(rules / name)
        (home / 'lib/token-notes.md').symlink_to(rules / 'guide/index.md')
        (home / 'skills/synced/notes').mkdir(parents=True)
        (home / 'skills/synced/notes/api_token.txt').write_text('fixture only\n')
        opened = sorted([home / 'CLAUDE.md', home / 'instructions', home / 'lib', home / 'lib/guide', home / 'lib/token-notes.md',
                         rules / 'guide', rules / 'guide/index.md'])

        with mock.patch.object(review_bot, 'CLAUDE_HOME', home), mock.patch.object(review_bot, 'HOME', self.root):
            paths = review_bot.instruction_paths()
            command = review_bot.codex_command(self.run_dir, self.root / 'source')
            allow = review_bot.sandbox_settings(REPO, 7, self.run_dir, None)['permissions']['allow']

        self.assertEqual(paths, opened)
        filesystem = next(setting for setting in command if setting.startswith('permissions.review-bot.filesystem='))
        self.assertIn(json.dumps(str(rules / 'guide')), filesystem)
        closed = ('tool', 'keys', 'login', 'skills')
        self.assertEqual([name for name in closed if f'/{name}"' in filesystem or f'/{name}/' in filesystem], [])
        reads = [rule for rule in allow if rule.startswith('Read(')]
        self.assertIn('Read(~/rules/guide/**)', reads)
        self.assertEqual([rule for rule in reads if any(f'/{name}' in rule for name in closed)], [])

    def advance_remote(self, rate):
        (self.repo / 'price.py').write_text(f'rate = {rate}\n')
        self.git('commit', '-qam', f'rate {rate}')
        return self.git('rev-parse', 'HEAD')

    def test_default_branch_fast_forwards_only_when_no_local_work_would_be_lost(self):
        self.git('branch', '-M', 'main')
        clone, other = self.root / 'clone', self.root / 'other'
        self.git('clone', '-q', str(self.repo), str(clone))
        local = lambda: self.git('-C', str(clone), 'rev-parse', 'refs/heads/main')
        # 체크아웃했고 깨끗하면 작업 트리까지 fast-forward한다.
        latest = self.advance_remote(3)
        self.assertEqual(review_bot.refresh_default_branch(clone), (latest, True))
        self.assertEqual(((clone / 'price.py').read_text(), local()), ('rate = 3\n', latest))
        # 미커밋 변경이 있으면 로컬은 그대로 두고 원격 최신 커밋을 돌려준다.
        (clone / 'price.py').write_text('unfinished\n')
        latest = self.advance_remote(4)
        self.assertEqual(review_bot.refresh_default_branch(clone), (latest, False))
        self.assertEqual((clone / 'price.py').read_text(), 'unfinished\n')
        # 체크아웃하지 않은 main은 ref만 옮긴다.
        self.git('-C', str(clone), 'checkout', '-q', '-f', '-b', 'work')
        self.assertEqual(review_bot.refresh_default_branch(clone), (latest, True))
        self.assertEqual(local(), latest)
        # 로컬 커밋이 있어 갈라진 main은 옮기지 않는다.
        self.git('-C', str(clone), 'worktree', 'add', '-q', str(other), 'main')
        (other / 'note.txt').write_text('local\n')
        self.git('-C', str(other), 'add', 'note.txt')
        self.git('-C', str(other), 'commit', '-qm', 'local work')
        mine = local()
        latest = self.advance_remote(5)
        self.assertEqual(review_bot.refresh_default_branch(clone), (latest, False))
        self.assertEqual(local(), mine)

    def test_named_branch_and_tag_are_read_from_a_fresh_temporary_worktree(self):
        self.git('branch', '-M', 'main')
        self.git('branch', 'feature', self.base)
        self.git('tag', 'v1', self.base)
        clone = self.root / 'reference'
        self.git('clone', '-q', str(self.repo), str(clone))
        def read(branch=None, tag=None):
            with review_bot.reference_checkout(clone, branch=branch, tag=tag) as checkout:
                self.assertNotEqual(checkout, clone)
                return self.git('-C', str(checkout), 'show', 'HEAD:price.py') + '\n'
        self.assertEqual(read(branch='feature'), 'rate = 1\n')
        self.git('branch', '-f', 'feature', self.head)
        self.assertEqual(read(branch='feature'), 'rate = 2\n')
        self.assertEqual(read(tag='v1'), 'rate = 1\n')
        self.git('branch', '-D', 'feature')
        with self.assertRaises(subprocess.CalledProcessError):
            read(branch='feature')
        self.assertEqual(self.git('-C', str(clone), 'worktree', 'list', '--porcelain').count('worktree '), 1)

    def test_codex_exec_reads_the_pinned_increment_and_produces_a_resumable_line_review(self):
        session = '12345678-1234-4567-89ab-123456789abc'
        execute = subprocess.run
        config = self.root / 'sources.json'
        config.write_text(json.dumps({'allowed_owners': [REPO.split('/')[0]],
                                      'codex_read_tools': [['docs@local', 'docs', 'read']]}))
        def cli(command, **options):
            if command[0] != str(review_bot.CODEX):
                return execute(command, **options)
            self.assertEqual(options['env']['CODEX_ACCOUNT'], account)
            self.assertNotIn('CODEX_HOME', options['env'])
            self.assertIn('default_permissions="review-bot"', command)
            flags = list(zip(command, command[1:]))
            self.assertEqual('--ignore-user-config' in command, not servers)
            self.assertIn(('--enable' if servers else '--disable', 'plugins'), flags)
            self.assertEqual('plugins.docs@local.mcp_servers.docs.tools.read.approval_mode="approve"' in command,
                             bool(servers))
            self.assertEqual(command[command.index('--model') + 1], 'gpt-6.2-astra')
            self.assertIn(('-c', 'model_reasoning_effort="xhigh"'), zip(command, command[1:]))
            self.assertIn('permissions.review-bot.network.enabled=false', command)
            self.assertEqual(any(s.startswith('mcp_servers.review_sources.command=') for s in command), bool(servers))
            self.assertEqual('list_sources' in options['input'], bool(servers))
            self.assertIn(('--enable' if servers else '--disable', 'apps'), flags)
            self.assertFalse(any('forced_chatgpt_workspace_id' in s for s in command))
            schema = json.loads(Path(command[command.index('--output-schema') + 1]).read_text())
            self.assertEqual('unverified' in schema['required'], bool(servers))
            source = Path(re.search(r', (/.+?/source)는 그 커밋', options['input']).group(1))
            self.assertEqual((source / 'price.py').read_text(), 'rate = 2\n')
            self.assertFalse((source / '.env.local').exists())
            patch = (self.run_dir / 'review.diff').read_text()
            self.assertIn(f'commit {self.head}', patch)
            self.assertIn('+rate = 2', patch)
            reply = {'event': event, 'commit_id': self.head, 'critical': critical, 'info': 0,
                     'body': '운영 배포 완료를 확인할 수 없습니다.' if event == 'INCOMPLETE' else '확인 부탁드립니다!',
                     'comments': []}
            if critical:
                reply['comments'].append({'path': 'price.py', 'line': 1, 'body': '요율을 확인해 주세요.', 'start_line': None})
            if servers:
                reply['unverified'] = ['운영 배포 완료 미확인'] if event == 'INCOMPLETE' else []
            Path(command[command.index('--output-last-message') + 1]).write_text(json.dumps(reply))
            print(json.dumps({'type': 'thread.started', 'thread_id': session}), file=options['stdout'])
            return subprocess.CompletedProcess(command, 0)

        with mock.patch.object(review_bot, 'clone_path', return_value=self.repo), \
             mock.patch.object(review_bot, 'gh', return_value=json.dumps({'baseRefOid': self.base})), \
             mock.patch.object(review_bot, 'current_login', return_value='me'), \
             mock.patch.object(review_bot, 'instruction_paths', return_value=[]), \
             mock.patch.object(review_bot.review_sources, 'CONFIG', config), \
             mock.patch.object(subprocess, 'run', side_effect=cli):
            sources = review_bot.source_servers(REPO)
            for account, servers, event, critical in [('personal', {}, 'COMMENT', 1), ('personal', sources, 'COMMENT', 1),
                                                      ('company', sources, 'INCOMPLETE', 0),
                                                      ('personal', sources, 'INCOMPLETE', 1)]:
                run = review_bot.run_codex(self.request, self.base, self.run_dir, account, servers)
                outcome = review_bot.judge(run, self.run_dir, self.head, require_evidence=bool(servers))
                if critical:
                    self.assertEqual((outcome['status'], outcome['event']), ('draft', 'COMMENT'))
                else:
                    self.assertEqual(outcome['status'], 'failed')

        self.assertEqual((run.session, outcome['status'], outcome['critical']), (session, 'draft', 1))
        comment, = review_bot.read_draft(self.run_dir)['comments']
        self.assertEqual(review_bot.read_draft(self.run_dir)['unverified'], ['운영 배포 완료 미확인'])
        self.assertEqual(comment['side'], 'RIGHT')
        self.assertNotIn('start_line', comment)

    def test_full_patch_checks_the_requested_commits_and_withholds_protected_changes(self):
        patch = self.run_dir / 'review.diff'
        review_bot.prepare_codex_diff(self.repo, self.base, self.head, None, patch)
        self.assertIn('+rate = 2', patch.read_text())
        (self.repo / '.env.local').write_text('changed fixture\n')
        self.git('commit', '-qam', 'change fixture')
        head = self.git('rev-parse', 'HEAD')
        for since in (None, self.base):
            with self.subTest(since=since), self.assertRaisesRegex(ValueError, '읽기 제한 파일'):
                review_bot.prepare_codex_diff(self.repo, self.base, head, since, patch)

    def test_incremental_merge_that_keeps_the_first_parent_still_checks_the_conflict_resolution(self):
        self.git('checkout', '-qb', 'side', self.base)
        (self.repo / '.env.local').write_text('side fixture\n')
        self.git('commit', '-qam', 'side')
        self.git('checkout', '-qb', 'review', self.head)
        (self.repo / '.env.local').write_text('first parent fixture\n')
        self.git('commit', '-qam', 'first parent')
        since = self.git('rev-parse', 'HEAD')
        with self.assertRaises(subprocess.CalledProcessError):
            self.git('merge', '--no-edit', 'side')
        self.git('checkout', '--ours', '.env.local')
        self.git('add', '.env.local')
        self.git('commit', '-qm', 'resolve')
        head = self.git('rev-parse', 'HEAD')

        with self.assertRaisesRegex(ValueError, '읽기 제한 파일'):
            review_bot.prepare_codex_diff(self.repo, self.base, head, since, self.run_dir / 'review.diff')


class GitHubReviewTest(unittest.TestCase):
    def test_posts_every_comment_with_its_range_and_without_local_draft_metadata(self):
        line = {'path': 'app.py', 'line': 3, 'side': 'RIGHT', 'body': '코멘트'}
        span = {**line, 'line': 9, 'start_line': 7, 'start_side': 'RIGHT'}
        draft = {'repo': REPO, 'number': 7, 'base_commit': NEW_HEAD,
                 'commit_id': HEAD, 'event': 'APPROVE', 'body': 'LGTM!',
                 'comments': [{**line, 'number': 1, 'severity': 'INFO'}, {**span, 'number': 2}]}
        response = subprocess.CompletedProcess([], 0, json.dumps({'html_url': REVIEW_URL}), '')

        with mock.patch.object(review_bot, 'run_command', return_value=response) as transport:
            url = review_bot.send_review(REPO, 7, draft)

        self.assertEqual(url, REVIEW_URL)
        self.assertEqual(json.loads(transport.call_args.kwargs['input']),
                         {'commit_id': HEAD, 'event': 'APPROVE', 'body': 'LGTM!', 'comments': [line, span]})


if __name__ == '__main__':
    unittest.main()
