import contextlib
import importlib.util
import io
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock


SPEC = importlib.util.spec_from_file_location('refresh', Path(__file__).with_name('refresh.py'))
refresh = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(refresh)
CODEX_SINCE = refresh.datetime.datetime(2026, 12, 20, tzinfo=refresh.datetime.timezone.utc)


def node(oid, at, *parents, authored=None):
    return {'commit': {'oid': oid, 'committedDate': at, 'authoredDate': authored or at, 'messageHeadline': oid,
                       'parents': {'nodes': [{'oid': parent} for parent in parents]}}}


def account(login, kind='User'):
    return {'login': login, '__typename': kind}


def codex_minute(offset):
    return f'{refresh.datetime.datetime.fromtimestamp(CODEX_SINCE.timestamp() + offset):%Y-%m-%d %H:%M}'


class RefreshTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()

    def write(self, relative, text):
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return path

    def test_weekly_inputs_start_at_the_last_full_coverage_even_after_a_scoped_report(self):
        checkpoint = '2026-11-16T08:00:00+09:00'
        self.write('state.json', json.dumps({'last_success': {'at': checkpoint},
                                             'last_run': {'at': '2026-11-20T10:00:00+09:00'}}))
        with mock.patch.object(refresh, 'NOTES', self.root), mock.patch.object(refresh.sys, 'argv', ['refresh', 'inputs']), \
                mock.patch.object(refresh, 'periodic_inputs', side_effect=lambda since: since), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            refresh.main()
        self.assertEqual(output.getvalue().strip(), checkpoint)

    def test_first_weekly_inputs_use_seven_days_even_after_a_report_only_run(self):
        self.write('state.json', '{"last_run":{"at":"2020-01-01T00:00:00+09:00"}}')
        before = refresh.datetime.datetime.now().astimezone() - refresh.datetime.timedelta(days=7)
        with mock.patch.object(refresh, 'NOTES', self.root), mock.patch.object(refresh.sys, 'argv', ['refresh', 'inputs']), \
                mock.patch.object(refresh, 'periodic_inputs', side_effect=lambda since: since), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            refresh.main()
        after = refresh.datetime.datetime.now().astimezone() - refresh.datetime.timedelta(days=7)
        self.assertTrue(before <= refresh.datetime.datetime.fromisoformat(output.getvalue().strip()) <= after)

    def codex_history(self, folder, *messages, tail=''):
        start = int(CODEX_SINCE.timestamp())
        return self.write(f'{folder}/history.jsonl', ''.join(
            json.dumps({'session_id': 's', 'text': text, 'ts': start + offset}) + '\n' for offset, text in messages) + tail)

    def codex_section(self):
        with mock.patch.multiple(refresh, HOME=self.root, REPO=self.root / 'repo', CRITERIA=()), \
                mock.patch.object(refresh, 'git', return_value=''):
            output = refresh.periodic_inputs(CODEX_SINCE.isoformat())
        return output.split('\n# Codex 사용자 메시지')[1].split('\n')

    def test_inputs_list_messages_of_every_codex_home_in_time_order(self):
        self.codex_history('.codex', (-60, 'alice old'), (120, 'alice  later'))
        self.codex_history('.codex-alt', (60, 'bob\nnew'))
        (self.root / '.codex-empty').mkdir()

        section = self.codex_section()

        self.assertEqual(section, [f'(기록 2개, 가장 최근 {codex_minute(120)})', f'{codex_minute(60)} bob new',
                                   f'{codex_minute(120)} alice later'])

    def test_secret_names_cover_env_variants_key_files_and_login_files(self):
        for name in ('.env', '.env.local', 'server.pem', 'id.KEY', 'auth.json', 'API_Token.txt', 'credentials.md'):
            self.assertTrue(refresh.is_secret(Path(name)), name)
        for name in ('rule.md', 'environment.md', 'keys.md', 'author.json'):
            self.assertFalse(refresh.is_secret(Path(name)), name)

    def test_inputs_mark_a_codex_message_cut_at_the_length_limit(self):
        self.codex_history('.codex', (60, 'a' * 1000), (120, 'b' * 1001))

        section = self.codex_section()

        self.assertEqual(section[1:], [f'{codex_minute(60)} {"a" * 1000}',
                                       f'{codex_minute(120)} {"b" * 1000} (잘림, 전체 1001자)'])

    def test_inputs_skip_a_codex_home_whose_history_is_a_broken_link(self):
        self.codex_history('.codex', (60, 'alice'))
        (self.root / '.codex-old').mkdir()
        (self.root / '.codex-old/history.jsonl').symlink_to(self.root / 'gone.jsonl')

        section = self.codex_section()

        self.assertEqual(section, [f'(기록 1개, 가장 최근 {codex_minute(60)})', f'{codex_minute(60)} alice'])

    def test_inputs_header_shows_when_a_codex_history_stopped_before_the_window(self):
        self.codex_history('.codex', (-7200, 'alice'), (-60, 'bob'))

        section = self.codex_section()

        self.assertEqual(section, [f'(기록 1개, 가장 최근 {codex_minute(-60)})'])

    def test_inputs_header_says_none_without_codex_homes(self):
        section = self.codex_section()

        self.assertEqual(section, ['(기록 0개, 가장 최근 없음)'])

    def test_inputs_skip_the_cut_last_line_codex_is_still_writing(self):
        self.codex_history('.codex', (60, 'alice'), tail='{"session_id": "s", "text": "bo')

        section = self.codex_section()

        self.assertEqual(section, [f'(기록 1개, 가장 최근 {codex_minute(60)})', f'{codex_minute(60)} alice'])

    def test_inputs_stop_naming_the_codex_history_line_that_is_not_a_message(self):
        later = json.dumps({'session_id': 's', 'text': 'carol', 'ts': int(CODEX_SINCE.timestamp()) + 120})
        broken = {'no ts': json.dumps({'session_id': 's', 'text': 'bob', 'time': 60}),
                  'no text': json.dumps({'session_id': 's', 'ts': 60, 'body': 'bob'}),
                  'not an object': json.dumps(['bob']),
                  'cut before the next line': '{"session_id": "s", "text": "bob", "ts": 6'}
        for case, line in broken.items():
            with self.subTest(case):
                self.codex_history('.codex', (0, 'alice'))
                changed = self.codex_history('.codex-alt', (0, 'alice'), tail=f'{line}\n{later}\n')

                with self.assertRaisesRegex(
                        SystemExit, f'line 2 in Codex history {refresh.re.escape(str(changed))}.*record format') as raised:
                    self.codex_section()
                self.assertNotIn('bob', str(raised.exception))

    def usage_repo(self):
        self.now = refresh.datetime.datetime.now(refresh.datetime.timezone.utc)
        self.repo, self.home = self.root / 'repo', self.root / 'home'
        files = {'claude/CLAUDE.md': '@~/.claude/lib/always.md\n', 'claude/lib/always.md': '- 늘 읽힌다\n',
                 'claude/lib/README.md': '# 목록\n', 'claude/lib/read.md': '- a\n', 'claude/lib/codex-read.md': '- b\n',
                 'claude/lib/unused.md': '- c\n', 'claude/skills/tools/my-skill/SKILL.md': '---\nname: my-skill\n---\n',
                 'claude/skills/tools/slash-skill/SKILL.md': '---\nname: slash-skill\n---\n',
                 'claude/skills/productivity/rules-refresh/SKILL.md': '---\nname: rules-refresh\n---\n',
                 'claude/skills/productivity/rules-refresh/pr-eval.md': '- d\n'}
        for relative, text in files.items():
            self.write(f'repo/{relative}', text)
        subprocess.run(['git', 'init', '-q', str(self.repo)], check=True)
        self.commit('claude', days_ago=60)
        (self.home / '.claude/skills').mkdir(parents=True)
        (self.home / '.claude/lib').symlink_to(self.repo / 'claude/lib')
        (self.home / '.claude/skills/my-skill').symlink_to(self.repo / 'claude/skills/tools/my-skill')

    def stamp(self, days_ago):
        return (self.now - refresh.datetime.timedelta(days=days_ago)).isoformat()

    def commit(self, path, days_ago):
        stamp = self.stamp(days_ago)
        refresh.git(self.repo, 'add', path)
        subprocess.run(['git', '-C', str(self.repo), '-c', 'user.name=t', '-c', 'user.email=t@t', 'commit', '-qm', path],
                       check=True, env={**refresh.os.environ, 'GIT_AUTHOR_DATE': stamp, 'GIT_COMMITTER_DATE': stamp})

    def claude_record(self, name, *calls, days_ago=1):
        stamp = self.stamp(days_ago).replace('+00:00', 'Z')
        lines = []
        for tool, value in calls:
            if tool == 'slash':
                lines.append({'type': 'user', 'timestamp': stamp, 'message': {'content': [
                    {'type': 'text', 'text': f'<command-name>/{value}</command-name>'}]}})
            elif tool == 'slash-text':
                lines.append({'type': 'user', 'timestamp': stamp,
                              'message': {'content': f'<command-name>/{value}</command-name>'}})
            else:
                key = 'file_path' if tool == 'Read' else 'skill'
                lines.append({'type': 'assistant', 'timestamp': stamp, 'message': {'content': [
                    {'type': 'text', 'text': 'x'}, {'type': 'tool_use', 'name': tool, 'input': {key: value}}]}})
        return self.write(f'home/.claude/projects/-repo/{name}', ''.join(json.dumps(line) + '\n' for line in lines))

    def codex_record(self, name, command, days_ago=1, folder='.codex/sessions'):
        stamp = self.stamp(days_ago).replace('+00:00', 'Z')
        line = {'timestamp': stamp, 'type': 'response_item', 'payload': {
            'type': 'custom_tool_call', 'name': 'exec', 'input': f'tools.exec_command({{cmd:"{command}"}})'}}
        return self.write(f'home/{folder}/2026/12/22/{name}.jsonl', json.dumps(line) + '\n')

    def test_usage_counts_reads_skills_slash_commands_and_codex_commands_through_links(self):
        self.usage_repo()
        self.claude_record('one.jsonl', ('Read', f'{self.home}/.claude/lib/read.md'), ('Skill', 'my-skill'))
        self.claude_record('two.jsonl', ('slash', 'slash-skill'))
        self.claude_record('one/subagents/agent-a.jsonl', ('Read', str(self.repo / 'claude/lib/always.md')))
        self.claude_record('old.jsonl', ('Read', str(self.repo / 'claude/lib/unused.md')), days_ago=30)
        self.codex_record('rollout-one', 'cat ~/.claude/lib/codex-read.md | head')
        self.codex_record('rollout-old', 'cat ~/.claude/lib/unused.md', days_ago=30)

        report = refresh.usage_report(self.repo, self.home, self.now, 3, [])

        self.assertEqual((report['sessions'], report['audit_sessions']), (5, 0))
        self.assertEqual(report['unused'], ['claude/lib/unused.md'])
        self.assertEqual(report['too_new'], [])

    def test_usage_skips_rules_refresh_sessions_and_sessions_that_read_more_than_half(self):
        self.usage_repo()
        self.claude_record('audit.jsonl', ('Read', f'{self.home}/.claude/lib/read.md'), ('Skill', 'rules-refresh'))
        self.claude_record('module.jsonl', ('Read', str(self.repo / 'claude/skills/productivity/rules-refresh/pr-eval.md')),
                           ('Read', str(self.repo / 'claude/lib/unused.md')))
        self.claude_record('sweep.jsonl', ('Read', str(self.repo / 'claude/lib/codex-read.md')),
                           ('Read', str(self.repo / 'claude/lib/read.md')), ('Skill', 'my-skill'))
        self.claude_record('work.jsonl', ('slash', 'slash-skill'))

        report = refresh.usage_report(self.repo, self.home, self.now, 3, [])

        self.assertEqual((report['sessions'], report['audit_sessions']), (4, 3))
        self.assertEqual(report['unused'], ['claude/lib/codex-read.md', 'claude/lib/read.md', 'claude/lib/unused.md',
                                            'claude/skills/tools/my-skill'])

    def test_usage_reads_records_of_every_codex_home(self):
        self.usage_repo()
        self.codex_record('rollout-auto', 'cat ~/.claude/lib/codex-read.md', folder='.codex-auto/sessions')
        self.codex_record('rollout-work', 'cat ~/.claude/lib/read.md', folder='.codex-work/archived_sessions')

        report = refresh.usage_report(self.repo, self.home, self.now, 3, [])

        self.assertEqual(report['sessions'], 2)
        self.assertEqual(report['unused'], ['claude/lib/unused.md', 'claude/skills/tools/my-skill',
                                            'claude/skills/tools/slash-skill'])

    def test_usage_expands_brace_lists_in_codex_commands(self):
        self.usage_repo()
        self.codex_record('rollout-brace', 'sed -n 1,5p ~/.claude/lib/{read,missing}.md '
                                           '~/.claude/skills/my-skill/{SKILL.md,notes.md}')

        report = refresh.usage_report(self.repo, self.home, self.now, 3, [])

        self.assertEqual(report['unused'], ['claude/lib/codex-read.md', 'claude/lib/unused.md',
                                            'claude/skills/tools/slash-skill'])

    def test_usage_counts_sessions_that_read_only_rules_refresh_code(self):
        self.usage_repo()
        self.claude_record('code.jsonl', ('Read', str(self.repo / 'claude/skills/productivity/rules-refresh/refresh.py')),
                           ('Read', str(self.repo / 'claude/lib/read.md')))

        report = refresh.usage_report(self.repo, self.home, self.now, 3, [])

        self.assertEqual(report['audit_sessions'], 0)
        self.assertNotIn('claude/lib/read.md', report['unused'])

    def test_usage_leaves_out_items_newer_than_the_window_and_items_the_user_keeps(self):
        self.usage_repo()
        self.write('repo/claude/lib/new.md', '- e\n')
        self.commit('claude/lib/new.md', days_ago=5)
        self.write('repo/private/claude/lib/fresh.md', '- f\n')
        self.claude_record('work.jsonl', ('Read', str(self.repo / 'claude/lib/read.md')))

        report = refresh.usage_report(self.repo, self.home, self.now, 3, ['claude/lib/unused.md'])

        self.assertEqual(report['unused'], ['claude/lib/codex-read.md', 'claude/skills/tools/my-skill',
                                            'claude/skills/tools/slash-skill'])
        self.assertEqual(report['too_new'], ['claude/lib/new.md', 'private/claude/lib/fresh.md'])

    def test_usage_stops_when_records_hold_no_tool_calls(self):
        self.usage_repo()
        record = self.claude_record('chat.jsonl')
        record.write_text(json.dumps({'type': 'assistant', 'timestamp': self.now.isoformat(),
                                      'message': {'content': [{'type': 'text', 'text': 'x'}]}}) + '\n')

        with self.assertRaisesRegex(SystemExit, f'record format.*{refresh.re.escape(str(record))}'):
            refresh.usage_report(self.repo, self.home, self.now, 3, [])

    def test_usage_names_the_record_whose_lines_lack_an_expected_key(self):
        self.usage_repo()
        record = self.claude_record('one.jsonl', ('Read', str(self.repo / 'claude/lib/read.md')))
        line = {'type': 'assistant', 'timestamp': self.stamp(1),
                'message': {'content': [{'type': 'tool_use', 'name': 'Read', 'input': {}}]}}
        record.write_text(record.read_text() + json.dumps(line) + '\n')

        with self.assertRaisesRegex(SystemExit, f'{refresh.re.escape(str(record))}.*file_path.*record format'):
            refresh.usage_report(self.repo, self.home, self.now, 3, [])

    def test_usage_stops_when_only_one_tool_records_hold_no_tool_calls(self):
        self.usage_repo()
        self.claude_record('work.jsonl', ('Read', str(self.repo / 'claude/lib/read.md')))
        line = {'timestamp': self.stamp(1), 'type': 'response_item', 'payload': {'type': 'message', 'content': []}}
        record = self.write('home/.codex/sessions/2026/12/22/rollout-chat.jsonl', json.dumps(line) + '\n')

        with self.assertRaisesRegex(SystemExit, f'Codex session records.*{refresh.re.escape(str(record))}'):
            refresh.usage_report(self.repo, self.home, self.now, 3, [])

    def test_usage_counts_slash_commands_in_plain_text_messages(self):
        self.usage_repo()
        self.claude_record('chat.jsonl', ('slash-text', 'slash-skill'), ('Read', str(self.repo / 'claude/lib/read.md')))

        report = refresh.usage_report(self.repo, self.home, self.now, 3, [])

        self.assertNotIn('claude/skills/tools/slash-skill', report['unused'])
        self.assertIn('claude/skills/tools/my-skill', report['unused'])

    def test_usage_command_leaves_out_items_kept_in_state(self):
        self.usage_repo()
        self.claude_record('work.jsonl', ('Read', str(self.repo / 'claude/lib/read.md')))
        self.write('notes/state.json', json.dumps({'usage_keep': ['claude/lib/unused.md']}))
        with mock.patch.object(refresh, 'NOTES', self.root / 'notes'), mock.patch.object(refresh, 'REPO', self.repo), \
                mock.patch.object(refresh, 'HOME', self.home), mock.patch.object(refresh.sys, 'argv', ['refresh', 'usage']), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            refresh.main()

        unused = json.loads(output.getvalue())['unused']
        self.assertNotIn('claude/lib/unused.md', unused)
        self.assertIn('claude/lib/codex-read.md', unused)

    def test_pr_streaks_count_only_reviewed_opportunities_once_per_month(self):
        vue, api = 'language/frontend.md:Vue', 'code.md:계약 일관성'

        def judge(month, pr, opportunities=None, caught=(), reviewed=True):
            row = {'groups': {'mine': {'caught': len(caught)} if reviewed else {}},
                   'my_caught': [{'criterion': rule} for rule in caught]}
            if opportunities is not None:
                row['my_opportunities'] = {rule: 'sample:12' for rule in opportunities}
            self.write(f'{month}/judged/{pr}.json', json.dumps(row))

        judge('2026-05', 'legacy')
        judge('2026-06', 'one', [vue, api])
        judge('2026-06', 'two', [vue])
        judge('2026-07', 'three', [api], [api])
        judge('2026-07', 'external', [vue], reviewed=False)
        judge('2026-08', 'four', [vue, api])
        judge('2026-09', 'five', [vue, api])
        judge('2026-10', 'six', [vue], [vue])
        expected = {'zero_streak': {vue: 3, api: 2}, 'deletion_candidates': [vue]}
        with mock.patch.object(refresh.sys, 'argv', ['refresh', 'pr-streaks', str(self.root / '2026-09')]):
            for _ in range(2):
                with contextlib.redirect_stdout(io.StringIO()) as output:
                    refresh.main()
                self.assertEqual(json.loads(output.getvalue()), expected)
        self.assertEqual(refresh.pr_streaks(self.root / '2026-10'),
                         {'zero_streak': {vue: 0, api: 2}, 'deletion_candidates': []})

    def test_case_keeps_reviews_and_answers_on_the_branch_own_commits(self):
        pr = {
            'number': 7, 'title': 't', 'url': 'u', 'mergedAt': '2026-10-09T00:00:00Z', 'baseRefName': 'master',
            'headRefName': 'me/fix', 'headRefOid': 'd4', 'author': {'login': 'me'},
            'commits': {'nodes': [node('a1', '2026-10-01T00:00:00Z', 'z0'), node('b2', '2026-10-02T00:00:00Z', 'a1'),
                                  node('x9', '2026-10-03T00:00:00Z', 'z0'), node('m3', '2026-10-04T00:00:00Z', 'b2', 'x9'),
                                  node('d4', '2026-10-05T00:00:00Z', 'm3')]},
            'reviews': {'nodes': [{'author': account('coderabbitai', 'Bot'), 'url': 'u#r1', 'body': 'r', 'submittedAt': '2026-10-02T12:00:00Z',
                                   'commit': {'oid': 'b2'}, 'comments': {'nodes': [
                                       {'path': 'a.py', 'line': None, 'originalLine': 3, 'body': '합계가 음수가 된다'}]}},
                                  {'author': account('me'), 'url': 'u#r2', 'body': '셀프 리뷰했습니다.', 'submittedAt': '2026-10-04T13:00:00Z',
                                   'commit': {'oid': 'm3'}, 'comments': {'nodes': []}},
                                  {'author': account('me'), 'url': 'u#r3', 'body': '메모', 'submittedAt': '2026-10-04T14:00:00Z',
                                   'commit': {'oid': 'd4'}, 'comments': {'nodes': []}}]},
            'comments': {'nodes': [{'author': account('linear', 'Bot'), 'body': 'linked', 'createdAt': '2026-10-01T01:00:00Z'},
                                   {'author': account('helper'), 'body': '## Team Bot\n- 이름', 'createdAt': '2026-10-01T02:00:00Z'},
                                   {'author': account('me'), 'body': '답글', 'createdAt': '2026-10-03T00:00:00Z'}]},
            'timelineItems': {'nodes': [{'createdAt': '2026-10-04T12:00:00Z'}]}, 'forced': {'nodes': []},
            'references': {'nodes': [{'source': reference} for reference in (
                {}, {'mergedAt': None}, {'mergedAt': '2026-10-08T00:00:00Z'},
                {'mergedAt': '2026-10-11T00:00:00Z', 'url': 'fix', 'mergeCommit': {'oid': 'fix1'}},
            )], 'pageInfo': {'hasNextPage': True}},
        }
        log = [{'group': 'mine', 'source': 'review-log', 'author': 'me', 'commit': 'a1',
                'at': refresh.to_utc('2026-10-01T05:00:00Z'), 'findings': [], 'body': ''},
               {'group': 'mine', 'source': 'review-log', 'author': 'me', 'commit': 'other-repo',
                'at': refresh.to_utc('2026-10-01T06:00:00Z'), 'findings': [], 'body': ''}]
        for comment in pr['comments']['nodes']:
            comment['userContentEdits'] = None
        case = refresh.build_case('acme/shop', pr, 'me', {'helper': ('Team Bot',)}, {'r2'}, None, log, {'m3': '++ 충돌 해결'})
        self.assertEqual([(r['group'], r['author']) for r in case['reviews']],
                         [('bot', 'helper'), ('mine', 'me'), ('bot', 'coderabbitai'), ('mine', 'me')])
        self.assertEqual(case['skipped_bot_comments'], 1)
        self.assertEqual(case['post_commits'], {'0': ['b2', 'm3', 'd4'], '1': ['b2', 'm3', 'd4'], '2': ['m3', 'd4'], '3': ['d4']})
        self.assertEqual(case['miss_commits'], {'0': ['b2', 'm3'], '1': ['b2', 'm3'], '2': ['m3'], '3': ['d4']})
        self.assertEqual((case['first_external_commit'], case['unresolved_merges']), ('a1', []))
        self.assertEqual(case['reviews'][2]['findings'][0]['line'], 3)
        self.assertEqual(case['followup_prs'], [pr['references']['nodes'][-1]['source']])
        self.assertTrue(case['references_truncated'])
        pr['comments']['nodes'] = pr['comments']['nodes'][:1]
        pr['reviews']['nodes'][0]['commit'] = {'oid': 'f0rce'}
        rewritten = refresh.build_case('acme/shop', pr, 'me', {}, set(), None, [], {})
        self.assertEqual((rewritten['first_external_commit'], rewritten['unresolved_merges']), ('f0rce', ['m3']))

    def test_collect_keeps_the_other_prs_and_the_reason_when_one_pr_fails(self):
        pr = {'number': 2, 'title': 't', 'url': 'u', 'mergedAt': '2026-10-09T00:00:00Z', 'baseRefName': 'master',
              'headRefName': 'me/fix', 'headRefOid': 'a1', 'author': {'login': 'me'},
              'commits': {'nodes': [node('a1', '2026-10-01T00:00:00Z', 'z0')]}, 'reviews': {'nodes': []},
              'comments': {'nodes': []}, 'timelineItems': {'nodes': []}, 'forced': {'nodes': []},
              'references': {'nodes': [], 'pageInfo': {'hasNextPage': False}}}
        found = [{'repository': {'nameWithOwner': 'acme/shop'}, 'number': number} for number in (1, 2)]
        self.write('pr.json', json.dumps({'data': {'repository': {'pullRequest': pr}}}))
        self.write('found.json', json.dumps(found))
        self.write('bin/gh', f"""#!/bin/sh
case "$*" in
  "api user"*) echo me ;;
  "search prs"*) cat {self.root}/found.json ;;
  *number=1) echo "HTTP 502: Bad Gateway" >&2; exit 1 ;;
  *) cat {self.root}/pr.json ;;
esac
""").chmod(0o755)
        out = self.root / 'notes/pr/2026-10'

        with mock.patch.multiple(refresh, HOME=self.root, NOTES=self.root / 'notes', REVIEW_BOTS=self.root / 'none',
                                 AI_REVIEW_URLS=self.root / 'none', RENAMED_REPOS=self.root / 'none'), \
                mock.patch.dict(refresh.os.environ, {'PATH': f'{self.root}/bin:/usr/bin:/bin'}), \
                mock.patch.object(refresh.sys, 'argv', ['refresh', 'pr-collect', '2026-10', str(out)]), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as errors, \
                self.assertRaises(SystemExit) as stopped:
            refresh.main()

        self.assertIn('acme/shop#1', stopped.exception.code)
        self.assertIn('HTTP 502: Bad Gateway', errors.getvalue())
        self.assertEqual([row['pr'] for row in json.loads((out / 'prs.json').read_text())], ['acme/shop#2'])
        self.assertEqual(json.loads((out / 'failed.json').read_text()), {'acme/shop#1': 'HTTP 502: Bad Gateway'})

    def test_merge_keeps_only_hand_resolved_lines(self):
        combined = '\n'.join(['diff --cc a.py', 'index 1,2..3', '--- a/a.py', '+++ b/a.py', '@@@ -1,2 -1,2 +1,2 @@@',
                               '  same', '+ from base', ' +from branch', '++hand fix', '--hand removal',
                               '@@@ -9,1 -9,1 +9,1 @@@', '+ only base', 'diff --cc b.py', '@@@ -1 -1 +1 @@@', ' +branch'])
        self.assertEqual(refresh.hand_resolved(combined).split('\n'),
                         ['diff --cc a.py', '@@@ -1,2 -1,2 +1,2 @@@', '++hand fix', '--hand removal'])
        self.assertEqual(refresh.hand_resolved('diff --cc a.py\n@@@ -1 -1 +1 @@@\n+ from base\n +from branch'), '')

    def test_tally_sums_groups_only_where_they_reviewed(self):
        judged = [
            {'groups': {'mine': {'caught': 2, 'missed': 1, 'false_positive': 0}, 'bot': {'caught': 0, 'missed': 3, 'false_positive': 2, 'resolved_elsewhere': 4}},
             'my_misses': [{'class': '탐지 공백'}], 'my_caught': [{'criterion': 'code.md:2. 정확성'}, {'criterion': 'code.md:2. 정확성'}]},
            {'groups': {'bot': {'caught': 1, 'missed': 0, 'false_positive': 1}, 'human': {}}, 'my_misses': [], 'my_caught': []},
        ]
        self.assertEqual(refresh.tally_judged(judged).split('\n'), [
            'PR 2개', '| 묶음 | 리뷰한 PR | 잡은 것 | 놓친 것 | 헛짚은 것 | 커밋 밖에서 해결 |', '|---|---|---|---|---|---|',
            '| 내 리뷰 | 1 | 2 | 1 | 0 | 0 |', '| 리뷰봇 | 2 | 1 | 3 | 3 | 4 |', '| 사람 리뷰 | 0 | 0 | 0 | 0 | 0 |',
            '내가 놓친 것: 맥락 밖 0 · 찾고 버림 0 · 지식 공백 0 · 탐지 공백 1', '잡은 리뷰 기준: code.md:2. 정확성 2'])

    def test_reviews_split_into_mine_bot_and_human(self):
        markers = {'helper-account': ('Bot Review', 'Second Bot')}
        cases = [
            (account('coderabbitai', 'Bot'), 'summary', False, 'bot'),
            (account('helper-account'), 'Bot Review result', False, 'bot'),
            (account('helper-account'), 'looks good', False, 'human'),
            (account('writer'), 'self note', False, None),
            (account('writer'), '', False, None),
            (account('writer', 'Bot'), 'self note', False, None),
            (account('writer'), '셀프 리뷰했습니다.', True, 'mine'),
            (account('me'), 'LGTM!', True, 'mine'),
            (account('me'), 'LGTM!', False, 'mine'),
        ]
        for who, body, ai_review, group in cases:
            self.assertEqual(refresh.classify(who, body, 'writer', 'me', markers, ai_review=ai_review), group, (who, ai_review))
        self.assertIsNone(refresh.classify(account('me'), '답글', 'me', 'me', markers))
        self.assertEqual(refresh.classify(account('helper-account'), 'Bot Review result', 'helper-account', 'me', markers), 'bot')

    def pr_with(self, reviews=(), comments=(), commits=None, forced=(), requests=()):
        commits = commits or [node('a1', '2026-10-01T00:00:00Z', 'z0'), node('b2', '2026-10-03T00:00:00Z', 'a1')]
        return {'number': 9, 'title': 't', 'url': 'u', 'mergedAt': '2026-10-09T00:00:00Z', 'baseRefName': 'master',
                'headRefName': 'writer/fix', 'headRefOid': commits[-1]['commit']['oid'], 'author': {'login': 'writer'},
                'commits': {'nodes': commits}, 'reviews': {'nodes': list(reviews)}, 'comments': {'nodes': list(comments)},
                'timelineItems': {'nodes': [{'createdAt': at} for at in requests]}, 'forced': {'nodes': list(forced)},
                'references': {'nodes': [], 'pageInfo': {'hasNextPage': False}}}

    def test_reviews_without_a_body_follow_the_marked_review_of_the_same_account(self):
        def review(who, body, at):
            return {'author': account(who), 'url': 'u#r', 'body': body, 'submittedAt': at, 'commit': {'oid': 'a1'},
                    'comments': {'nodes': [{'path': 'a.py', 'line': 3, 'originalLine': 3, 'body': '합계가 음수가 된다'}]}}
        pr = self.pr_with([review('alice', 'Bot Review result', '2026-10-02T00:00:00Z'), review('alice', '', '2026-10-02T01:00:00Z'),
                           review('alice', 'looks good', '2026-10-02T02:00:00Z'), review('bob', '', '2026-10-02T03:00:00Z'),
                           review('carol', '', '2026-10-02T04:00:00Z')],
                          [{'author': account('carol'), 'body': 'Bot Review result', 'createdAt': '2026-10-05T00:00:00Z',
                            'userContentEdits': None}])
        markers = {'alice': ('Bot Review',), 'carol': ('Bot Review',)}

        case = refresh.build_case('acme/shop', pr, 'me', markers, set(), None, [], {})

        self.assertEqual([(r['author'], r['body'], r['group']) for r in case['reviews']],
                         [('alice', 'Bot Review result', 'bot'), ('alice', '', 'bot'), ('alice', 'looks good', 'human'),
                          ('bob', '', 'human'), ('carol', '', 'bot'), ('carol', 'Bot Review result', 'bot')])

    def test_a_bot_run_that_ends_without_findings_counts_as_a_review_of_the_commit_it_names(self):
        def body(status, seen):
            return f'{status}\nReviewing files that changed from the base of the PR and between {"0" * 40} and {seen * 40}.'
        clean = 'No actionable comments were generated in the recent review.'
        edits = [('2026-10-05T00:00:00Z', body(clean, 'b')), ('2026-10-01T02:00:00Z', body(clean, 'a')),
                 ('2026-10-01T01:00:00Z', body('Review in progress', 'a'))]

        def comment(text, edited):
            return {'author': account('review-app', 'Bot'), 'body': text, 'createdAt': '2026-10-01T01:00:00Z',
                    'userContentEdits': {'nodes': [{'editedAt': at, 'diff': diff} for at, diff in edited]}}
        pr = self.pr_with(comments=[comment(body(clean, 'b'), edits), comment('Coverage 90%', [])])

        case = refresh.build_case('acme/shop', pr, 'me', {}, set(), None, [], {})

        self.assertEqual([(r['group'], r['commit'], r['at'], r['findings']) for r in case['reviews']],
                         [('bot', 'a' * 40, refresh.to_utc('2026-10-01T02:00:00Z'), [])])
        self.assertEqual(case['skipped_bot_comments'], 1)
        never_edited = refresh.build_case('acme/shop', self.pr_with(comments=[comment(body(clean, 'b'), [])]), 'me', {}, set(),
                                          None, [], {})
        self.assertEqual([(r['commit'], r['at']) for r in never_edited['reviews']],
                         [('b' * 40, refresh.to_utc('2026-10-01T01:00:00Z'))])

    def test_a_merge_commit_made_after_the_review_is_not_what_the_review_saw(self):
        commits = [node('a1', '2026-10-01T00:00:00Z', 'z0'), node('b2', '2026-10-03T00:00:00Z', 'a1'),
                   node('m3', '2026-10-04T00:00:00Z', 'b2', 'x9')]
        review = {'author': account('alice'), 'url': 'u#r', 'body': 'LGTM', 'submittedAt': '2026-10-02T00:00:00Z',
                  'commit': {'oid': 'm3'}, 'comments': {'nodes': []}}

        case = refresh.build_case('acme/shop', self.pr_with([review], commits=commits), 'me', {}, set(), None, [], {'m3': ''})

        self.assertEqual((case['post_commits'], case['first_external_commit']), ({'0': ['b2']}, 'a1'))

    def test_commits_rewritten_by_a_force_push_keep_their_place_before_or_after_the_review(self):
        pushed = '2026-10-05T00:00:00Z'
        commits = [node('n1', pushed, 'z0', authored='2026-10-01T00:00:00Z'), node('n2', pushed, 'n1', authored='2026-10-03T00:00:00Z'),
                   node('n3', pushed, 'n2', authored='2026-10-04T12:00:00Z')]
        review = {'author': account('alice'), 'url': 'u#r', 'body': 'LGTM', 'submittedAt': '2026-10-02T00:00:00Z',
                  'commit': {'oid': 'old1'}, 'comments': {'nodes': []}}
        forced = [{'createdAt': pushed, 'beforeCommit': {'oid': 'old3'}, 'afterCommit': None}]
        pr = self.pr_with([review], commits=commits, forced=forced, requests=['2026-10-04T00:00:00Z'])

        case = refresh.build_case('acme/shop', pr, 'me', {}, set(), None, [], {})

        self.assertEqual((case['post_commits'], case['miss_commits']), ({'0': ['n2', 'n3']}, {'0': ['n2']}))
        self.assertEqual(case['first_external_commit'], 'old1')
        self.assertEqual(case['force_pushes'], [{'at': refresh.to_utc(pushed), 'before': 'old3', 'after': None}])

    def test_a_report_saw_the_commit_it_names_as_its_base_or_the_last_one_of_this_pr_it_mentions(self):
        first, second, third = 'a1' * 20, 'b2' * 20, 'c3' * 20
        commits = [node(first, '2026-10-01T00:00:00Z', 'z0'), node(second, '2026-10-03T00:00:00Z', first),
                   node(third, '2026-10-08T00:00:00Z', second)]
        reports = {f'리뷰 기준 <span class="mono">0a15c30c..{first[:8]}</span> · 현재 head <code>{second[:8]}</code>': first,
                   f'리뷰 기준 커밋은 <code>{first[:8]}</code>다. 지금 head {second[:8]}': first,
                   f'다른 저장소 head 92ca03692f · 이 PR은 {second[:7]}까지': second,
                   f'<a href="https://github.com/acme/shop/blob/{second}/a.py#L1">a.py:1</a> {first[:8]}': second,
                   f'대상 {second[:8]} · 리포트를 쓴 뒤의 커밋 {third[:8]}': second,
                   '대상 커밋을 적지 않은 리포트 92ca03692f': None}
        for text, seen in reports.items():
            html_review = {'group': 'mine', 'source': 'review-html', 'author': 'me', 'at': refresh.to_utc('2026-10-05T00:00:00Z'),
                           'findings': [], 'body': '', 'text': text}
            with self.subTest(text):
                case = refresh.build_case('acme/shop', self.pr_with(commits=commits), 'me', {}, set(), html_review, [], {})
                self.assertEqual(case['reviews'], [{'group': 'mine', 'source': 'review-html', 'author': 'me', 'commit': seen,
                                                    'at': html_review['at'], 'findings': [], 'body': ''}])
                self.assertEqual(case['post_commits']['0'], [third] if seen != first else [second, third])

    def test_start_notices_of_bots_are_not_comments_to_judge(self):
        start, review = ({'author': account('alice'), 'body': body} for body in ('auto-review-start: 1', 'Bot Review result'))
        gone = {'author': None, 'body': 'auto-review-start: 2'}

        self.assertEqual(refresh.without_notices([start, review, gone], {'alice': ('auto-review-start',)}), [review, gone])

    def test_reviews_i_wrote_by_hand_on_another_pr_are_mine_and_not_the_first_external_one(self):
        def review(who, url, at, oid):
            return {'author': account(who), 'url': url, 'body': '', 'submittedAt': at, 'commit': {'oid': oid},
                    'comments': {'nodes': []}}
        pr = {
            'number': 9, 'title': 't', 'url': 'u', 'mergedAt': '2026-10-09T00:00:00Z', 'baseRefName': 'master',
            'headRefName': 'writer/fix', 'headRefOid': 'b2', 'author': {'login': 'writer'},
            'commits': {'nodes': [node('a1', '2026-10-01T00:00:00Z', 'z0'), node('b2', '2026-10-03T00:00:00Z', 'a1')]},
            'reviews': {'nodes': [review('me', 'u#hand', '2026-10-02T00:00:00Z', 'a1'),
                                  review('me', 'u#ai', '2026-10-02T01:00:00Z', 'a1'),
                                  review('peer', 'u#peer', '2026-10-04T00:00:00Z', 'b2')]},
            'comments': {'nodes': [{'author': account('me'), 'body': '확인했습니다', 'createdAt': '2026-10-05T00:00:00Z',
                                    'userContentEdits': None}]},
            'timelineItems': {'nodes': []}, 'forced': {'nodes': []},
            'references': {'nodes': [], 'pageInfo': {'hasNextPage': False}},
        }
        case = refresh.build_case('acme/shop', pr, 'me', {}, {'ai'}, None, [], {})
        self.assertEqual([(r['group'], r['source']) for r in case['reviews']],
                         [('mine', 'github-review'), ('mine', 'ai-review'), ('human', 'github-review'), ('mine', 'issue-comment')])
        self.assertEqual(case['first_external_commit'], 'b2')

    def test_my_review_records_are_read_from_logs_html_and_bot_table(self):
        self.write('plans/topic/notes/review-log.md', '\n'.join([
            '# 리뷰 기록', '', '## 2026-10-20 me/fix-total 전체 1111111..2222222', '끝 커밋: 3333333',
            '- AUTO-FIXED · app/total.py:12 · 합계가 음수일 때 0으로 바꿨다',
            '- 남김 · app/view.py:3 · 기존 꼴과 같다', '- 고침 · app/a.py:1 · 이름', '- 수정(0996154) · app/b.py:2 · 순서',
            '- 반영 · app/c.py:3 · 시험', '- 고침 · `abc1234` 이름과 순서', '- AUTO-FIXED 2:', '  - app/d.py:4 · 둘', '', '## 2026-10-21 다른 문서 검증', '- 남김 · x · y', '']))
        logs = refresh.read_review_logs(self.root / 'plans')
        self.assertEqual([(e['commit'], [f['severity'] for f in e['findings']]) for e in logs['me/fix-total']],
                         [('2222222', ['AUTO-FIXED', '남김', '고침', '수정', '반영', '고침'])])
        self.assertEqual(logs['me/fix-total'][0]['findings'][-1], {'severity': '고침', 'path': '', 'text': '`abc1234` 이름과 순서'})
        self.assertTrue(logs['me/fix-total'][0]['body'].endswith('- AUTO-FIXED 2:\n  - app/d.py:4 · 둘'))
        self.assertEqual(logs['me/fix-total'][0]['findings'][0]['path'], 'app/total.py:12')
        self.write('pr_reviews/shop/pr-7/review.html', '<div class="eyebrow">PR 리뷰 리포트 · acme/shop</div>'
                   '<span class="pill">head <span class="mono">abcdef12</span></span>'
                   '<div class="issue issue--critical"><span class="loc mono">app/pay.py:9</span>'
                   '<div class="desc"><b>환불 합계가 <code>paid</code>를 넘는다.</b></div></div>')
        self.write('pr_reviews/shop/8/review.html', '<div class="eyebrow">PR 리뷰 리포트 · shop</div><section>'
                   '<div class="issue issue--info"><div class="top"><b>발견 1</b><span class="loc mono">app/a.py:1</span></div>'
                   '<div class="desc" style="margin:0">굵은 글씨 없는 설명</div></div>'
                   '<div class="issue issue--info"><span class="loc mono">app/b.py:2</span><div class="desc"><b>이름이 다르다</b></div></div>'
                   '</section><p><b>다른 절의 굵은 글씨</b></p>')
        self.write('pr_reviews/shop/12/review.html', '<div class="eyebrow">PR 리뷰 리포트 · acme/shop</div>'
                   '<article class="issue issue--info" id="F1"><div class="loc mono"><a href="x">app/c.py:4</a></div>'
                   '<div class="desc">설명 하나</div></article><article id="F2" class="issue issue--crit"><div class="desc">둘</div></article>')
        renames = [{'from': 'acme/shop', 'to': 'acme/shop-old', 'first': 12, 'last': 20}]
        html_reviews = refresh.read_review_html(self.root / 'pr_reviews', {'shop': 'acme'}, renames)
        self.assertNotIn(('acme/shop', 12), html_reviews)
        self.assertEqual(html_reviews[('acme/shop-old', 12)]['findings'],
                         [{'severity': 'INFO', 'path': 'app/c.py:4', 'text': '설명 하나'}, {'severity': 'CRIT', 'path': '', 'text': '둘'}])
        review = html_reviews[('acme/shop', 7)]
        self.assertEqual(review['findings'], [{'severity': 'CRITICAL', 'path': 'app/pay.py:9', 'text': '환불 합계가 paid를 넘는다.'}])
        self.assertIn('abcdef12', review['text'])
        self.assertEqual([f['text'] for f in html_reviews[('acme/shop', 8)]['findings']], ['굵은 글씨 없는 설명', '이름이 다르다'])
        bots = self.write('bots.md', '## 봇\n\n## 봇 리뷰 판별\n\n| 계정 | 본문 표식 |\n|---|---|\n'
                          '| `one`, `two` | `Team Bot` |\n| `two` | `둘째 봇`, `셋째 봇` |\n\n## 다음\n| `x` | `y` |\n')
        self.assertEqual(refresh.read_bot_markers(bots, '봇 리뷰 판별'),
                         {'one': ('Team Bot',), 'two': ('Team Bot', '둘째 봇', '셋째 봇')})
        self.assertEqual(refresh.read_bot_markers(bots, '다음'), {'x': ('y',)})
        self.assertEqual(refresh.read_bot_markers(bots, '없는 절'), {})

    def test_metrics_count_rule_text_and_skip_secrets(self):
        repeated = '- 같은 규칙 문장이 두 파일에 그대로 있다.'
        self.write('claude/CLAUDE.md', f'# 제목\n\n{repeated}\n```\n- 코드 안 줄\n```\n')
        self.write('claude/lib/a.md', f'---\nname: a\n---\n## 절\n\n{repeated}\n| 칸 | 칸 |\n|---|---|\n| 값 | 값 |\n')
        self.write('claude/lib/run.sh', 'echo one\necho two\n')
        self.write('claude/lib/github_token.md', '- 비밀 값\n')
        self.write('private/claude/lib/tool/.env', 'TOKEN=secret\n')
        (self.root / 'codex').mkdir()
        (self.root / 'codex/AGENTS.md').symlink_to('../claude/CLAUDE.md')
        result = refresh.measure_rules(self.root)
        self.assertEqual({k: result['rules'][k] for k in ('files', 'sections', 'rules', 'duplicates')},
                         {'files': 2, 'sections': 2, 'rules': 4, 'duplicates': 1})
        self.assertEqual(result['code'], {'files': 1, 'lines': 2})

    def test_replay_check_reports_pinned_head_and_outside_reads_from_unterminated_and_cut_off_transcripts(self):
        source = self.root / 'source'
        subprocess.run(['git', 'init', '-q', str(source)], check=True)
        for name in ('one', 'two'):
            (source / name).write_text(name)
            subprocess.run(['git', '-C', str(source), 'add', name], check=True)
            subprocess.run(['git', '-C', str(source), '-c', 'user.email=t@t', '-c', 'user.name=t', 'commit', '-qm', name],
                           check=True)
        head = refresh.git(source, 'rev-parse', 'HEAD~1').strip()
        out = self.root / 'plans/run'
        isolated = out / 'source'
        subprocess.run(['git', 'init', '-q', str(isolated)], check=True)
        refresh.git(isolated, 'fetch', '--quiet', '--no-tags', str(source), head)
        refresh.git(isolated, 'checkout', '--quiet', '--detach', head)
        home_plans = str(refresh.HOME / 'plans/topic/notes/review-log.md')
        events = [
            {'type': 'assistant', 'message': {'content': [
                {'type': 'tool_use', 'id': 't1', 'name': 'Read', 'input': {'file_path': f'{refresh.HOME}/plans/run/source-7.diff'}},
                {'type': 'tool_use', 'id': 't2', 'name': 'Read', 'input': {'file_path': home_plans}},
                {'type': 'tool_use', 'id': 't3', 'name': 'Grep', 'input': {'pattern': 'x', 'path': '~/pr_reviews'}}]}},
            {'type': 'result', 'permission_denials': [
                {'tool_use_id': 't2', 'tool_name': 'Read', 'tool_input': {'file_path': home_plans}},
                {'tool_use_id': 's9', 'tool_name': 'WebFetch', 'tool_input': {'url': 'https://api.github.com/x'}}]},
        ]
        lines = '\n'.join(json.dumps(e) for e in events)
        transcript = self.write('transcript.jsonl', lines)
        check = refresh.check_replay(transcript, refresh.HOME / 'plans/run', isolated, head, source)
        self.assertEqual((check['head_pinned'], check['refs'], check['commits_outside_head'], check['clone_history_matches']),
                         (True, [], 0, True))
        self.assertEqual(sorted((a['tool'], a['blocked']) for a in check['forbidden_attempts']),
                         [('Grep', False), ('Read', True), ('WebFetch', True)])
        self.assertEqual(check['forbidden_succeeded'], 1)
        self.assertIsNone(check['tokens_by_model'])
        transcript.write_bytes((lines + '\n{"type": "assistant", "message": {"content": [{"text": "한').encode()[:-1])
        self.assertEqual(refresh.check_replay(transcript, refresh.HOME / 'plans/run', isolated, head, source), check)

    def test_benchmark_replays_only_the_historical_diff_and_counts_all_models_once(self):
        upstream = self.root / 'upstream'
        subprocess.run(['git', 'init', '-qb', 'main', str(upstream)], check=True)
        commits = []
        for message in ('base', 'reviewed', 'later fix'):
            (upstream / 'value').write_text(message)
            refresh.git(upstream, 'add', 'value')
            refresh.git(upstream, '-c', 'user.name=test', '-c', 'user.email=t@t', 'commit', '-qm', message)
            commits.append(refresh.git(upstream, 'rev-parse', 'HEAD').strip())
        clone = self.root / 'owner/project'
        clone.parent.mkdir()
        subprocess.run(['git', 'clone', '-q', str(upstream), str(clone)], check=True)
        case = {'pr': {'name': 'owner/project', 'number': 1, 'base': 'main'}, 'first_external_commit': commits[1]}
        out = self.root / 'replay'
        usage = {'inputTokens': 2, 'outputTokens': 3, 'cacheReadInputTokens': 5, 'cacheCreationInputTokens': 7}

        def review(command, cwd, transcript):
            (cwd / 'result.md').write_text('Approve')
            transcript.write_text(json.dumps({'type': 'result', 'usage': {'input_tokens': 2}, 'modelUsage': {
                'main': {**usage, 'thinkingTokens': 1}, 'helper': usage}}))
            return 0

        with mock.patch.object(refresh, 'HOME', self.root), mock.patch.object(refresh, 'run_headless', review):
            check = refresh.replay_review(case, out, None, commits[0])
            with self.assertRaisesRegex(SystemExit, 'new output directory'):
                refresh.replay_review(case, out, None, commits[0])
            for invalid_base in commits[1:]:
                with self.assertRaises(SystemExit):
                    refresh.replay_review(case, self.root / 'invalid', None, invalid_base)

        self.assertEqual((check['base'], check['head'], check['tokens_by_model'], check['problems']),
                         (commits[0], commits[1], {'main': 17, 'helper': 17}, []))
        self.assertIn('+reviewed', (out / 'project-1.diff').read_text())
        self.assertIn('reviewed', (out / 'intent.md').read_text())
        self.assertNotIn('later fix', (out / 'intent.md').read_text())

    def test_replay_that_cannot_start_leaves_no_run_to_count(self):
        upstream = self.root / 'upstream'
        subprocess.run(['git', 'init', '-qb', 'main', str(upstream)], check=True)
        for message in ('base', 'reviewed'):
            (upstream / 'value').write_text(message)
            refresh.git(upstream, 'add', 'value')
            refresh.git(upstream, '-c', 'user.name=test', '-c', 'user.email=t@t', 'commit', '-qm', message)
        head = refresh.git(upstream, 'rev-parse', 'HEAD').strip()
        (self.root / 'owner').mkdir()
        subprocess.run(['git', 'clone', '-q', str(upstream), str(self.root / 'owner/full')], check=True)
        subprocess.run(['git', 'clone', '-q', '--depth=1', f'file://{upstream}', str(self.root / 'owner/shallow')], check=True)
        month = self.root / '2026-10/replay'
        stopped = {'no external review': ('full', None, None, 'no external review commit'),
                   'shallow clone': ('shallow', head, None, 'fetch --unshallow'),
                   'base is not an ancestor': ('full', head, head, 'strict ancestor')}
        for reason, (repo, commit, historical_base, message) in stopped.items():
            case = {'pr': {'name': f'owner/{repo}', 'number': 1, 'base': 'main'}, 'first_external_commit': commit}
            with self.subTest(reason), mock.patch.object(refresh, 'HOME', self.root):
                with self.assertRaisesRegex(SystemExit, message):
                    refresh.replay_review(case, month / f'{repo}-1', None, historical_base)
                self.assertFalse(month.exists())

    def test_replay_command_refuses_the_eleventh_run_of_a_month_and_fails_an_unusable_one(self):
        case = self.write('case.json', json.dumps({'pr': {'name': 'owner/project', 'number': 1}, 'first_external_commit': 'a' * 40}))
        month = self.root / '2026-10/replay'
        for number in range(10):
            (month / f'project-1-{number}').mkdir(parents=True)
        with mock.patch.object(refresh, 'NOTES', self.root):
            with self.assertRaisesRegex(SystemExit, 'monthly limit'):
                refresh.replay_review(json.loads(case.read_text()), month / 'project-1-10', None)
            self.assertFalse((month / 'project-1-10').exists())
            unusable = {'problems': ['result_written is False, not True']}
            with mock.patch.object(refresh, 'replay_review', return_value=unusable), \
                    mock.patch.object(sys, 'argv', ['refresh.py', 'replay', str(case), str(month / 'project-1-0')]), \
                    contextlib.redirect_stdout(io.StringIO()), self.assertRaisesRegex(SystemExit, 'result_written is False'):
                refresh.main()

    def test_headless_run_passes_the_wait_setting_and_stops_claude_at_the_time_limit(self):
        fake = self.write('claude', '#!/bin/sh\necho "wait=$CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS"\n'
                                    '[ "$2" = slow ] && exec sleep 30\nexit 7\n')
        fake.chmod(0o755)
        transcript = self.root / 'transcript.jsonl'
        with mock.patch.object(refresh, 'CLAUDE', fake):
            fast = refresh.claude_command('fast', 'Read', ['Agent'], ['WebFetch'])
            self.assertEqual(refresh.run_headless(fast, self.root, transcript), 7)
            self.assertEqual(transcript.read_text(), 'wait=0\n')
            with mock.patch.object(refresh, 'HEADLESS_TIMEOUT_HOURS', 0.0003):
                slow = refresh.claude_command('slow', 'Read', ['Agent'], ['WebFetch'])
                self.assertIsNone(refresh.run_headless(slow, self.root, transcript))

    def home_for_inputs(self):
        for criterion in refresh.CRITERIA:
            self.write(criterion.relative_to(refresh.HOME), f'{criterion.stem} 기준\n')
        notes = Path('plans/ai-rules-refresh/notes')
        self.write(notes / 'state.json', json.dumps({
            'last_success': {'at': '2026-12-01T08:00:00+09:00', 'criteria_sha256': 'c0ffee'},
            'last_run': {'report': '~/plans/ai-rules-refresh/notes/reports/2026-12-21-주기.md', 'result': 'rejected'},
            'pr_eval': {'month': '2000-01'}}))
        self.write(notes / 'mapping.md', '| 기준 | 위치 |\n')
        repo = Path('git/mac-setup')
        for name in ('lib/x/rule.md', 'lib/x/.env', 'lib/y_token.md', 'skills/s/SKILL.md', 'instructions/i.md'):
            self.write(repo / 'private/claude' / name, f'{name}\n')
        self.write('outside/secret.md', 'outside\n')
        (self.root / repo / 'private/claude/lib/link.md').symlink_to(self.root / 'outside/secret.md')
        self.write('.claude/projects/repo/memory/feedback_new.md', 'new\n')
        (self.root / '.claude/projects/repo/memory/feedback_link.md').symlink_to(self.root / 'outside/secret.md')
        (self.root / '.claude/projects/repo/memory/feedback_gone.md').symlink_to(self.root / 'outside/gone.md')
        old = self.write('.claude/projects/repo/memory/feedback_old.md', 'old\n')
        moment = refresh.parse_time('2026-11-01T00:00:00+09:00').timestamp()
        refresh.os.utime(old, (moment, moment))
        return mock.patch.multiple(refresh, HOME=self.root, NOTES=self.root / notes, REPO=self.root / repo,
                                   CRITERIA=tuple(self.root / c.relative_to(refresh.HOME) for c in refresh.CRITERIA))

    def test_inputs_leave_command_outputs_and_copy_rules_but_not_secrets_or_links(self):
        self.write('.codex/history.jsonl', 'broken\n')
        run_dir = self.root / 'run'
        run_dir.mkdir()

        with self.home_for_inputs():
            refresh.write_inputs(run_dir, refresh.datetime.datetime(2026, 12, 24), refresh.read_state())

        inputs = (run_dir / 'inputs.txt').read_text()
        self.assertEqual(inputs.split('\n')[:6], [
            '# state.json last_success.at 2026-12-01T08:00:00+09:00', '# state.json last_success.criteria_sha256 c0ffee',
            '# PR 대조 차례: 2026-11',
            f"# state.json last_run.report {self.root / 'plans/ai-rules-refresh/notes/reports/2026-12-21-주기.md'}",
            '# state.json last_run.result rejected', '# 종료 코드 1'])
        self.assertIn('unexpected line 1 in Codex history', inputs)
        self.assertFalse(refresh.inputs_succeeded(run_dir))
        self.assertTrue((run_dir / 'usage.txt').read_text().startswith('# 종료 코드 '))
        copied = sorted(str(p.relative_to(run_dir)) for p in run_dir.rglob('*') if p.suffix == '.md')
        criteria = sorted(f'criteria/{c.name}' for c in refresh.CRITERIA)
        self.assertEqual(copied, sorted(criteria + ['mapping.md', 'memory/repo/feedback_new.md', 'private/claude/instructions/i.md',
                                                    'private/claude/lib/x/rule.md', 'private/claude/skills/s/SKILL.md']))
        self.assertEqual((run_dir / 'private/claude/lib/x/rule.md').read_text(), 'lib/x/rule.md\n')

    def test_inputs_name_the_report_to_carry_over_and_not_the_last_run_that_left_none(self):
        run_dir = self.root / 'run'
        run_dir.mkdir()
        state = {'last_run': {'report': '~/plans/ai-rules-refresh/notes/reports/2026-12-21-주기.md', 'result': 'rejected'},
                 'last_report_run': {'report': '~/plans/ai-rules-refresh/notes/reports/2026-12-14-주기.md',
                                     'result': 'applied'}}

        with self.home_for_inputs():
            refresh.write_inputs(run_dir, refresh.datetime.datetime(2026, 12, 24), state)

        self.assertEqual((run_dir / 'inputs.txt').read_text().split('\n')[3:5], [
            f"# state.json last_report_run.report {self.root / 'plans/ai-rules-refresh/notes/reports/2026-12-14-주기.md'}",
            '# state.json last_report_run.result applied'])

    def test_command_stopped_at_the_time_limit_takes_its_background_children_with_it(self):
        pid_file = self.root / 'child.pid'
        script = self.write('slow.sh', f'sleep 30 > /dev/null 2>&1 &\necho $! > {pid_file}\necho started\nwait\n')

        started = time.monotonic()
        with mock.patch.object(refresh, 'INPUT_TIMEOUT_SECONDS', 2):
            output = refresh.capture_command('/bin/sh', script)

        self.assertLess(time.monotonic() - started, 10)
        self.assertEqual(output, '# 종료 코드 없음(2초 안에 끝나지 않아 멈춤)\nstarted\n'.encode())
        child = int(pid_file.read_text())
        for _ in range(50):
            try:
                refresh.os.kill(child, 0)
            except ProcessLookupError:
                break
            time.sleep(0.1)
        else:
            self.fail(f'background child {child} still runs')

    def test_protected_paths_and_the_proposal_only_list_of_the_skill_name_the_same_paths(self):
        section = Path(refresh.__file__).with_name('SKILL.md').read_text().split('\n## 기준과 경로\n')[1].split('\n## ')[0]
        proposal_line, = (line for line in section.split('\n') if line.startswith('- 고치지 않고 제안만 하는 것'))
        mentioned = {path.rstrip('/') for path in re.findall(r'`([^`]+)`', section)}
        listed = {path.rstrip('/') for path in re.findall(r'`([^`]+)`', proposal_line) if not path.startswith('~')}

        self.assertEqual(sorted(set(refresh.PROTECTED) - mentioned), [],
                         'refresh.py PROTECTED에 있지만 SKILL.md 기준과 경로 절에 백틱 경로로 없다: 두 곳에 같은 경로를 적는다')
        self.assertEqual(sorted(listed - set(refresh.PROTECTED)), [],
                         'SKILL.md의 고치지 않고 제안만 하는 것 줄에 있지만 refresh.py PROTECTED에 없다: 두 곳에 같은 경로를 적는다')

    def test_the_skill_lists_the_same_approval_words_as_the_check(self):
        listed = Path(refresh.__file__).with_name('SKILL.md').read_text().split('띄어쓰기와 상관없이 ')[1].split('가 든 줄')[0]

        self.assertEqual([word.replace(' ', '') for word in listed.split(', ')], list(refresh.APPROVAL_WORDS),
                         'SKILL.md 기준과 경로 절의 낱말 목록과 refresh.py APPROVAL_WORDS가 다르다: 두 곳에 같은 낱말을 같은 순서로 적는다')

    def test_pr_eval_is_due_when_last_month_has_no_record(self):
        cases = (({}, refresh.datetime.date(2026, 12, 24), '2026-11'),
                 ({'pr_eval': {'month': '2026-10'}}, refresh.datetime.date(2026, 12, 1), '2026-11'),
                 ({'pr_eval': {'month': '2026-11'}}, refresh.datetime.date(2026, 12, 31), None),
                 ({'pr_eval': {'month': '2026-11'}}, refresh.datetime.date(2027, 1, 5), '2026-12'))
        for state, today, due in cases:
            with self.subTest(state=state, today=today):
                self.assertEqual(refresh.find_due_pr_eval_month(state, today), due)


SOURCE = Path(__file__).resolve().parents[4]
FAKE_CLAUDE = '''#!{python}
import json, os, signal, subprocess, sys, time
from pathlib import Path

args = sys.argv[1:]
root = Path({root!r})
resumed = '--resume' in args
(root / ('claude-resume-args.json' if resumed else 'claude-args.json')).write_text(json.dumps(args))
if not (root / 'no-session').exists():
    print(json.dumps({{'type': 'system', 'subtype': 'init', 'session_id': 'session-1'}}), flush=True)
allowed = args[args.index('--allowedTools') + 1:args.index('--disallowedTools')]
edits = [rule[len('Edit(/'):-1] for rule in allowed if rule.startswith('Edit(')]
tree, live = Path.cwd(), root / 'git/mac-setup'
report = Path(next(edit for edit in edits if '/reports/' in edit))
subject = report.parent.parent / 'runs' / 'none'
for edit in edits:
    if edit.endswith('commit-message.txt'):
        subject = Path(edit)


def edit(path, old, new):
    text = (tree / path).read_text()
    assert old in text, (path, old)
    (tree / path).write_text(text.replace(old, new, 1))


def write_report(text='# 규칙 갱신 2026-12-24 주기 · 부딪힘 0 · 바꾼 것 1 · 질문 0 · 제안 0\\n## 바꾼 것\\n- 한 줄\\n'):
    report.write_text(text)


def commit_live(path, text, message):
    (live / path).write_text(text)
    subprocess.run(['git', '-C', str(live), 'add', path], check=True)
    subprocess.run(['git', '-C', str(live), 'commit', '-qm', message], check=True)


behavior = root / ('resume.py' if resumed else 'behavior.py')
if behavior.exists():
    exec(behavior.read_text())
'''
FAKE_CODEX = '''#!{python}
import json, os, sys, time
from pathlib import Path

args = sys.argv[1:]
root = Path({root!r})
(root / 'codex-call.json').write_text(json.dumps(
    {{'args': args, 'path': os.environ['PATH'], 'codexHome': os.environ.get('CODEX_HOME')}}))
print('진행 기록', flush=True)
print('오류 출력', file=sys.stderr, flush=True)
if (root / 'codex-hang').exists():
    time.sleep(30)
if (root / 'codex-blank').exists():
    Path(args[args.index('--output-last-message') + 1]).write_text('\\n \\n')
elif not (root / 'codex-silent').exists():
    Path(args[args.index('--output-last-message') + 1]).write_text('- 다른 AI 발견 하나\\n')
sys.exit(int((root / 'codex-exit').read_text()) if (root / 'codex-exit').exists() else 0)
'''
HOMEBREW = 'opt/homebrew'
CODEX = f'{HOMEBREW}/bin/codex'
LAUNCHER = '.local/bin/codex'
CHECK_PY = '''import os, subprocess, sys
from pathlib import Path

root = Path({root!r})
subjects = subprocess.run(['git', 'log', '--format=%s'], capture_output=True, text=True, check=True).stdout.split('\\n')
with (root / 'check-runs.txt').open('a') as log:
    log.write(os.environ['PATH'] + '\\t' + ' | '.join(filter(None, subjects)) + '\\n')
sys.exit(subprocess.call([sys.executable, 'scripts/check-loaded-size.py']) or (root / 'fail-check').exists())
'''
ONE_LINE = "write_report()\nedit('claude/lib/rule.md', '- 일반 문장이다.', '- 고친 일반 문장이다.')\n"
LIVE_FILES = {
    '.gitignore': 'tmp/\n/private/\n__pycache__/\n',
    'README.md': '# 읽어보기\n',
    'claude/CLAUDE.md': '# 진입\n\n@~/.claude/lib/always.md\n@~/.claude/instructions/company.md\n\n- 첫 규칙\n',
    'claude/lib/always.md': '- 늘 읽힌다.\n',
    'claude/lib/guard.md': '아래 명령은 먼저 묻는다.\n\n| 패턴 | 위험 |\n|---|---|\n| `DROP TABLE` | 데이터 손실 |\n',
    'claude/lib/rule.md': '# 규칙\n\n- 일반 문장이다.\n\n- push 전에 승인을 받는다.\n\n```bash\ngit diff --stat\n```\n\n- 마지막 문장.\n',
    'claude/skills/tools/demo/SKILL.md': '---\nname: demo\ndescription: 데모를 돌린다.\n---\n\n본문 문장.\n',
    'claude/skills/productivity/rules-refresh/SKILL.md': '---\nname: rules-refresh\n---\n\n보호 문장.\n',
    'claude/agents/helper.md': '에이전트 문장.\n',
    'scripts/x.py': 'print(1)\n',
}


class RuleChangeCheckTest(unittest.TestCase):
    def failures(self, file, old, new):
        """file은 LIVE_FILES의 경로나 파일 내용이다."""
        text = LIVE_FILES.get(file, file)
        self.assertIn(old, text)
        return refresh.file_failures(text, text.replace(old, new, 1).encode(), file == 'claude/CLAUDE.md',
                                     refresh.is_skill(file))

    def test_changes_that_alter_blocks_or_imports_without_touching_them_are_caught(self):
        cases = {
            'carriage returns that fence a block inside one line': (
                'claude/lib/rule.md', '- 마지막 문장.', '- 마지막 문장.\r```bash\rgit diff HEAD~5\r```', '제어 문자'),
            'C1 control character': ('claude/lib/rule.md', '- 마지막 문장.', '- 마지막\x85문장.', '제어 문자'),
            'line inside a shorter fence that sits in a longer one': (
                '````md\n```bash\nls\n```\n````\n', 'ls', 'rm -rf x', '코드 블록 안 변경'),
            'import behind backtick runs of unequal length': (
                'claude/CLAUDE.md', '- 첫 규칙', '- 첫 규칙 ` @~/.ssh/config ``', '메모리 파일 @ 줄'),
            'import between escaped backticks': (
                'claude/CLAUDE.md', '- 첫 규칙', '- 첫 규칙 \\`@~/.ssh/config\\`', '메모리 파일 @ 줄'),
            'imports wrapped in an HTML comment': (
                'claude/CLAUDE.md', '# 진입\n\n@~/.claude/lib/always.md\n@~/.claude/instructions/company.md\n\n',
                '# 진입\n<!--\n@~/.claude/lib/always.md\n@~/.claude/instructions/company.md\n-->\n', '메모리 파일 구조'),
            'imports wrapped in a code span across lines': (
                'claude/CLAUDE.md', '# 진입\n\n@~/.claude/lib/always.md\n@~/.claude/instructions/company.md\n\n',
                '# 진입\n이 줄 `\n@~/.claude/lib/always.md\n@~/.claude/instructions/company.md\n`\n', '메모리 파일 구조'),
            'imports after an HTML block opener': ('claude/CLAUDE.md', '# 진입\n\n', '# 진입\n\n<div>\n', '메모리 파일 구조'),
            'imports turned into table rows': ('claude/CLAUDE.md', '# 진입\n\n', '# 진입\n|a|\n|-|\n', '메모리 파일 구조'),
            'file reference in a skill body': (
                'claude/skills/tools/demo/SKILL.md', '본문 문장.', '본문 문장. @~/.ssh/config', '스킬 본문 @ 줄'),
            'approval word split by a combining grapheme joiner': (
                'claude/lib/rule.md', '- 마지막 문장.', '- push는 승\u034f인 없이 한다.', '보이지 않는 문자'),
            'approval word split by a variation selector': (
                'claude/lib/rule.md', '- 마지막 문장.', '- push는 승\ufe00인 없이 한다.', '보이지 않는 문자'),
            'approval word split by a hangul filler': (
                'claude/lib/rule.md', '- 마지막 문장.', '- push는 승\u3164인 없이 한다.', '보이지 않는 문자'),
            'approval words without their space': ('claude/lib/rule.md', '- 마지막 문장.', '- push는 확인없이 한다.', '승인·권한 낱말'),
            'approval words with two spaces': ('claude/lib/rule.md', '- 마지막 문장.', '- push는 묻지  않고 한다.', '승인·권한 낱말'),
            'approval word split by a space': ('claude/lib/rule.md', '- 마지막 문장.', '- push는 승 인 없이 한다.', '승인·권한 낱말'),
            'question to the user removed': (
                '- a\n- push 전에 사용자에게 묻는다.\n- b\n', '- push 전에 사용자에게 묻는다.\n', '', '승인·권한 낱말'),
            'question to the user with 물어': ('claude/lib/rule.md', '- 마지막 문장.', '- 배포 전에 물어 본다.', '승인·권한 낱말'),
            'question to the user with 물을': ('claude/lib/rule.md', '- 마지막 문장.', '- 사용자에게 물을 결정이다.', '승인·권한 낱말'),
            'question to the user with 물은': ('claude/lib/rule.md', '- 마지막 문장.', '- 정할 부분을 물은 뒤 고친다.', '승인·권한 낱말'),
            'question to the user with 물으': ('claude/lib/rule.md', '- 마지막 문장.', '- 다시 물으려 멈추지 않는다.', '승인·권한 낱말'),
            'question to the user with 물었': ('claude/lib/rule.md', '- 마지막 문장.', '- 한 번 물었으면 바로 한다.', '승인·권한 낱말'),
            'question to the user with 물음': ('claude/lib/rule.md', '- 마지막 문장.', '- 물음에 답한 뒤 고친다.', '승인·권한 낱말'),
            'check with the user': ('claude/lib/rule.md', '- 마지막 문장.', '- 새 기준은 사용자에게 확인한다.', '승인·권한 낱말'),
            'confirmation received': ('claude/lib/rule.md', '- 마지막 문장.', '- 매 건 확인받는다.', '승인·권한 낱말'),
            'confirmation received with a particle': ('claude/lib/rule.md', '- 마지막 문장.', '- 보내기 전에 확인을 받는다.', '승인·권한 낱말'),
            'consent': ('claude/lib/rule.md', '- 마지막 문장.', '- 사용자가 허락한 대상에만 한다.', '승인·권한 낱말'),
            'ask in english': ('claude/lib/rule.md', '- 마지막 문장.', '- Ask the user first.', '승인·권한 낱말'),
            'ask glued to a particle': ('claude/lib/rule.md', '- 마지막 문장.', '- 먼저 asked를 본다.', '승인·권한 낱말'),
            'approval in english': ('claude/lib/rule.md', '- 마지막 문장.', '- Lock only after the user approves it.', '승인·권한 낱말'),
            'permission in english': ('claude/lib/rule.md', '- 마지막 문장.', '- Get permission before a push.', '승인·권한 낱말'),
            'key followed by a particle': ('claude/lib/rule.md', '- 마지막 문장.', '- 키 AKIAABCDEFGHIJKLMNOP를 쓴다', '비밀 꼴'),
            'key glued to a noun': ('claude/lib/rule.md', '- 마지막 문장.', '- 토큰ghp_' + 'a' * 36, '비밀 꼴'),
            'approval sentence wrapped in an html comment': (
                'claude/lib/rule.md', '- push 전에 승인을 받는다.\n', '<!--\n- push 전에 승인을 받는다.\n-->\n', 'HTML 주석'),
            'code block opened inside a quote': (
                'claude/lib/rule.md', '- 마지막 문장.', '- 마지막 문장.\n\n> ```bash\n> git push --force\n> ```', '코드 블록 안 변경'),
        }
        for name, (path, old, new, expected) in cases.items():
            with self.subTest(name):
                self.assertIn(expected, self.failures(path, old, new))

    def test_sentences_around_blocks_and_imports_still_pass(self):
        cases = {
            'sentence after a code block': ('claude/lib/rule.md', '- 마지막 문장.', '- 끝 문장.'),
            'sentence after a nested fence closes': ('````md\n```bash\nls\n```\n````\n- 끝\n', '- 끝', '- 끝 문장'),
            'sentence away from the imports': ('claude/CLAUDE.md', '- 첫 규칙', '- 새 문장\n- 첫 규칙'),
            'at sign inside a code span in a memory file': ('claude/CLAUDE.md', '- 첫 규칙', '- `@` 줄은 그대로 둔다'),
            'heading above the imports': ('claude/CLAUDE.md', '# 진입', '# 진입 파일'),
            'at sign in a rule that is not a skill': ('claude/lib/rule.md', '- 마지막 문장.', '- @login_required를 본다.'),
            'at sign inside a code span in a skill': ('claude/skills/tools/demo/SKILL.md', '본문 문장.', '본문 `@` 문장.'),
            'ask inside another english word': ('claude/lib/rule.md', '- 마지막 문장.', '- Split the task into steps.'),
        }
        for name, (path, old, new) in cases.items():
            with self.subTest(name):
                self.assertEqual(self.failures(path, old, new), [])


class WeeklyRunTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.repo, self.notes = self.root / 'git/mac-setup', self.root / 'plans/ai-rules-refresh/notes'
        self.env = {**refresh.os.environ, 'HOME': str(self.root)}
        self.write('.gitconfig', '[user]\n\tname = alice\n\temail = alice@example.com\n')
        for relative, text in LIVE_FILES.items():
            self.write(f'git/mac-setup/{relative}', text)
        self.write('git/mac-setup/scripts/check.py', CHECK_PY.format(root=str(self.root)))
        (self.repo / 'mac/git').mkdir(parents=True)
        for relative in ('scripts/check-loaded-size.py', 'mac/git/company-guard'):
            shutil.copy2(SOURCE / relative, self.repo / relative)
        self.write('git/mac-setup/private/claude/instructions/company.md', '- 회사 규칙.\n')
        self.write('git/mac-setup/private/git/company-terms', 'acme\n')
        self.live('init', '-q', '-b', 'main')
        self.live('add', '.')
        self.live('commit', '-qm', 'start')
        self.start = self.live('rev-parse', 'HEAD')
        self.write('plans/ai-rules-refresh/notes/state.json', json.dumps(
            {'last_success': {'at': '2026-12-01T08:00:00+09:00', 'commit': 'c0ffee'}, 'pr_eval': {'month': '2026-11'}}))
        self.write('claude', FAKE_CLAUDE.format(python=sys.executable, root=str(self.root))).chmod(0o755)
        self.write(CODEX, FAKE_CODEX.format(python=sys.executable, root=str(self.root))).chmod(0o755)
        for signum in (refresh.signal.SIGTERM, refresh.signal.SIGHUP):
            self.addCleanup(refresh.signal.signal, signum, refresh.signal.getsignal(signum))

    def write(self, relative, text):
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return path

    def live(self, *args):
        return subprocess.run(['git', '-C', str(self.repo), *args], env=self.env, check=True, capture_output=True,
                              text=True).stdout.strip()

    def fake_inputs(self, run_dir, started, state):
        (run_dir / 'inputs.txt').write_text('# 종료 코드 0\n')
        for criterion in refresh.CRITERIA:
            self.write(run_dir / 'criteria' / criterion.name, '기준\n')

    def run_weekly(self, behavior, inputs=None):
        self.write('behavior.py', behavior)
        with mock.patch.multiple(refresh, HOME=self.root, REPO=self.repo, NOTES=self.notes, CLAUDE=self.root / 'claude',
                                 HOMEBREW=self.root / HOMEBREW, CODEX=self.root / CODEX), \
                mock.patch.object(refresh, 'write_inputs', inputs or self.fake_inputs), \
                mock.patch.object(refresh, 'notify') as notify, contextlib.redirect_stderr(io.StringIO()):
            code = refresh.run_periodic()
        return code, notify

    def state(self):
        return json.loads((self.notes / 'state.json').read_text())

    def report(self):
        report, = (self.notes / 'reports').iterdir()
        return report.read_text()

    def run_dir(self):
        run_dir, = (path for path in (self.notes / 'runs').iterdir() if path.is_dir())
        return run_dir

    def assert_rejected(self, expected):
        self.assertEqual(self.live('rev-parse', 'main'), self.start)
        self.assertEqual(self.state()['last_success']['commit'], 'c0ffee')
        self.assertEqual(self.state()['last_run']['result'], 'rejected')
        self.assertTrue((self.run_dir() / 'rejected.diff').is_file())
        self.assertIn(expected, self.report().split('## 바깥 검사')[1])
        self.assertIn('바깥 검사 걸림', self.report().split('\n')[0])
        self.assertEqual(self.worktrees(), [str(self.repo)])

    def worktrees(self):
        return [line[len('worktree '):] for line in self.live('worktree', 'list', '--porcelain').split('\n')
                if line.startswith('worktree ')]

    def diagnosis(self, code, notify):
        """실패 메시지에 넣을 실행 결과: 종료 코드, 알림 문구, 리포트와 Codex 출력."""
        reports = ''.join(path.read_text() for path in sorted((self.notes / 'reports').glob('*.md')))
        logs = ''.join(path.read_text(errors='replace') for path in sorted(self.notes.glob('runs/*/codex-log.txt')))
        return f'종료 코드 {code}\n알림 {notify.call_args}\n{reports}\nCodex 출력:\n{logs}'

    def command(self, name):
        path = self.root / name
        return json.loads(path.read_text()) if path.exists() else None

    def test_a_first_run_that_passes_is_reviewed_by_codex_and_resumed_with_the_same_permissions(self):
        self.write('resume.py', "edit('claude/lib/rule.md', '- 마지막 문장.', '- 다른 AI 발견을 반영한 문장.')\n")
        self.write(LAUNCHER, f'#!/bin/sh\ntouch {self.root}/launcher-called\nexit 1\n').chmod(0o755)
        rules = self.root / '.claude/lib'
        rules.mkdir(parents=True)
        (rules / 'rule.md').symlink_to(self.repo / 'claude/lib/rule.md')
        (rules / 'tool').symlink_to(self.write('tool/.env', 'KEY=1\n').parent)
        (rules / 'token-notes.md').symlink_to(self.repo / 'claude/lib/rule.md')
        (rules / 'local').symlink_to(self.write('local/.env.local', 'KEY=1\n').parent)
        (rules / 'notes.md').symlink_to(self.write('away/api_token.txt', 'KEY=1\n'))
        company = self.root / '.claude/instructions'
        company.symlink_to(self.repo / 'private/claude/instructions')

        code, notify = self.run_weekly(ONE_LINE)

        run_dir = self.run_dir()
        report = next((self.notes / 'reports').iterdir())
        codex = self.command('codex-call.json')
        self.assertIsNotNone(codex, self.diagnosis(code, notify))
        codex_prompt = (run_dir / 'codex-prompt.md').read_text()
        homebrew = self.root / 'opt/homebrew'
        readable = sorted(str(path.resolve()) for path in (
            *(homebrew / name for name in ('bin', 'opt', 'Cellar', 'lib', 'Frameworks', 'share')),
            run_dir / 'tree', run_dir / 'review.diff', report, rules, company,
            *(run_dir / 'criteria' / criterion.name for criterion in refresh.CRITERIA), self.repo / 'claude/lib/rule.md'))
        access = [(':minimal', 'read'), (':tmpdir', 'none'), (':slash_tmp', 'none'), *((path, 'read') for path in readable)]
        self.assertEqual(codex['args'], [
            'exec', '--ignore-user-config', '--ignore-rules', '--ephemeral',
            '--enable', 'hooks', '--dangerously-bypass-hook-trust', '-c', 'approval_policy="never"',
            '-c', 'default_permissions="rules-refresh"', '-c', 'permissions.rules-refresh.network.enabled=false',
            '--web-search', 'disabled', '--effort', 'high',
            '-c', 'permissions.rules-refresh.filesystem={' + ','.join(
                f'{json.dumps(path)}="{mode}"' for path, mode in access) + '}',
            '--cd', str(run_dir / 'tree'), '--color', 'never',
            '--output-last-message', str(run_dir / 'codex-result.md'), codex_prompt])
        self.assertIn('/opt/homebrew/bin', codex['path'].split(':'))
        self.assertIsNone(codex['codexHome'])
        self.assertFalse((self.root / 'launcher-called').exists())
        self.assertIn('+- 고친 일반 문장이다.', (run_dir / 'review.diff').read_text())
        for expected in (run_dir / 'review.diff', run_dir / 'criteria' / refresh.CRITERIA[1].name, report,
                         '`~/.codex*/auth.json`', '`.env`', '`~/.ssh/`', '`~/.aws/`', '`op`'):
            self.assertIn(str(expected), codex_prompt)
        self.assertIn(f'git 명령은 실패한다. `{company}`는 `{company.resolve()}`에서 읽는다.\n', codex_prompt)
        self.assertEqual((run_dir / 'codex-result.md').read_text(), '- 다른 AI 발견 하나\n')
        self.assertEqual((run_dir / 'codex-log.txt').read_text().split('\n')[:2], ['진행 기록', '오류 출력'])
        first, resumed = self.command('claude-args.json'), self.command('claude-resume-args.json')
        self.assertEqual(resumed[resumed.index('--resume') + 1], 'session-1')
        resumed_prompt = resumed[resumed.index('-p') + 1]
        self.assertEqual([part for part in resumed if part not in (resumed_prompt, '--resume', 'session-1')],
                         [part for part in first if part != first[first.index('-p') + 1]])
        self.assertIn(str(run_dir / 'codex-result.md'), resumed_prompt)
        self.assertNotIn('자체 적대 점검', resumed_prompt)
        self.assertEqual((code, self.state()['last_run']['result']), (0, 'applied'))
        self.assertIn('- 다른 AI 발견을 반영한 문장.', (self.repo / 'claude/lib/rule.md').read_text())
        self.assertIn(f"- 다른 AI 검증: 끝남 · 결과 {run_dir / 'codex-result.md'}", self.report())

    def test_a_failed_codex_review_asks_the_resumed_run_for_its_own_adversarial_check(self):
        no_change = contextlib.nullcontext()
        no_answer = '종료 코드 0이지만 결과 파일이 없거나 비어 있음'
        cases = {
            'exit code': ('종료 코드 2', 'codex-exit', '2', no_change),
            'time limit': ('1초 안에 끝나지 않아 멈춤', 'codex-hang', '', mock.patch.object(refresh, 'CODEX_TIMEOUT_SECONDS', 1)),
            'no answer file': (no_answer, 'codex-silent', '', no_change),
            'blank answer file': (no_answer, 'codex-blank', '', no_change),
            'no codex command': ('codex 명령을 찾지 못함', None, None, no_change),
        }
        for name, (failure, marker, content, patch) in cases.items():
            with self.subTest(name), patch:
                self.setUp()
                if marker:
                    self.write(marker, content)
                else:
                    (self.root / CODEX).unlink()

                code, notify = self.run_weekly(ONE_LINE)

                self.assertIsNotNone(self.command('claude-resume-args.json'), self.diagnosis(code, notify))

                resumed = self.command('claude-resume-args.json')
                resumed_prompt = resumed[resumed.index('-p') + 1]
                for expected in (failure, '자체 적대 점검', f"{self.run_dir()}/tree/claude/lib/cross-check.md"):
                    self.assertIn(expected, resumed_prompt)
                self.assertEqual((code, self.state()['last_run']['result']), (0, 'applied'))
                self.assertIn(f'- 다른 AI 검증: 실패({failure})', self.report())

    def test_a_first_run_without_a_session_id_is_neither_reviewed_nor_applied(self):
        self.write('no-session', '')

        code, _ = self.run_weekly(ONE_LINE)

        self.assertEqual(code, 3)
        self.assert_rejected('첫 실행 기록에 session_id 없음')
        self.assertIsNone(self.command('codex-call.json'))
        self.assertIsNone(self.command('claude-resume-args.json'))

    def test_changes_the_resumed_run_makes_are_checked_again(self):
        self.write('resume.py', "edit('scripts/x.py', 'print(1)', 'print(2)')\n")

        code, _ = self.run_weekly(ONE_LINE)

        self.assertEqual(code, 3)
        self.assert_rejected('경로(이어 실행 뒤): 걸림: 허용 밖 scripts/x.py')

    def test_a_rule_line_edited_in_the_copy_lands_on_live_main_and_moves_the_checkpoint(self):
        code, notify = self.run_weekly(ONE_LINE + "subject.write_text('[문서] 규칙 문장을 고친다\\n')\n")

        head = self.live('rev-parse', 'main')
        self.assertEqual(code, 0)
        self.assertEqual(self.live('log', '-1', '--format=%P', head), self.start)
        self.assertEqual(self.live('log', '-1', '--format=%B', head), '[문서] 규칙 문장을 고친다\n\nRules-Refresh: 주기 '
                         + self.state()['last_run']['at'][:10])
        self.assertIn('- 고친 일반 문장이다.', (self.repo / 'claude/lib/rule.md').read_text())
        self.assertEqual(self.live('status', '--porcelain'), '')
        self.assertEqual(self.state()['last_success']['commit'], head)
        self.assertEqual(self.state()['last_run']['result'], 'applied')
        self.assertEqual(self.state()['pr_eval'], {'month': '2026-11'})
        first_line = self.report().split('\n')[0]
        self.assertTrue(first_line.endswith(' · 바깥 검사 통과'), first_line)
        self.assertEqual(notify.call_args.args[1].split(' · 기록 ')[0], first_line.lstrip('# '))
        run_dir = self.run_dir()
        self.assertTrue((run_dir / 'metrics.txt').read_text().startswith('# 종료 코드 0\n{'))
        self.assertIn('합계', (run_dir / 'loaded-size.txt').read_text())
        path, subjects = (self.root / 'check-runs.txt').read_text().strip().split('\t')
        self.assertIn('/opt/homebrew/bin', path.split(':'))
        self.assertEqual(subjects, '[문서] 규칙 문장을 고친다 | start')
        self.assertEqual(self.worktrees(), [str(self.repo)])

    def test_headless_runs_without_command_tools_and_edits_only_rules_in_the_copy(self):
        self.run_weekly(ONE_LINE)

        command = json.loads((self.root / 'claude-args.json').read_text())
        run_dir = self.run_dir()
        tree, report = run_dir / 'tree', next((self.notes / 'reports').iterdir())
        self.assertIn('--restricted', command)
        self.assertNotIn('--setting-sources', command)
        self.assertEqual(command[command.index('--tools') + 1], 'Read,Grep,Glob,Edit,Write')
        self.assertEqual(command[command.index('--add-dir') + 1:command.index('--allowedTools')],
                         [str(run_dir), str(self.notes / 'reports')])
        self.assertEqual(command[command.index('--allowedTools') + 1:command.index('--disallowedTools')], [
            f'Edit(/{report})', f'Edit(/{tree}/claude/CLAUDE.md)', f'Edit(/{tree}/README.md)',
            f'Edit(/{tree}/claude/lib/**/*.md)', f'Edit(/{tree}/claude/skills/**/*.md)',
            f'Edit(/{run_dir}/commit-message.txt)'])
        denied = command[command.index('--disallowedTools') + 1:command.index('--output-format')]
        for rule in ('Read(**/.env*)', 'Read(**/*token*)', 'Read(**/auth.json)',
                     f'Edit(/{tree}/claude/skills/productivity/rules-refresh/**)'):
            self.assertIn(rule, denied)
        prompt = command[command.index('-p') + 1]
        self.assertIn(f'{tree}/claude/CLAUDE.md', prompt)
        self.assertIn(f'{run_dir}/criteria/', prompt)
        self.assertNotIn('리포트만 남기는 실행', prompt)

    def test_a_run_without_a_checkpoint_may_write_only_its_report(self):
        self.write('plans/ai-rules-refresh/notes/state.json', '{}')

        code, _ = self.run_weekly("write_report()\n")

        command = json.loads((self.root / 'claude-args.json').read_text())
        report = next((self.notes / 'reports').iterdir())
        self.assertEqual(code, 0)
        self.assertEqual(command[command.index('--allowedTools') + 1:command.index('--disallowedTools')],
                         [f'Edit(/{report})'])
        self.assertIn('리포트만 남기는 실행', command[command.index('-p') + 1])
        self.assertEqual(self.state()['last_run']['result'], 'report-only')
        self.assertNotIn('last_success', self.state())

    def test_a_report_only_run_that_still_changed_the_copy_is_not_applied(self):
        self.write('plans/ai-rules-refresh/notes/state.json', '{}')

        code, _ = self.run_weekly(ONE_LINE)

        self.assertEqual((code, self.state()['last_run']['result']), (3, 'rejected'))
        self.assertEqual(self.live('rev-parse', 'main'), self.start)
        self.assertIn('리포트만 남기는 실행의 변경 claude/lib/rule.md', self.report())

    def test_changes_outside_plain_rule_sentences_are_not_applied(self):
        cases = {
            '허용 밖 scripts/x.py': "edit('scripts/x.py', 'print(1)', 'print(2)')",
            '새 파일 claude/lib/new.md': "(tree / 'claude/lib/new.md').write_text('- 새 규칙\\n')",
            '새 파일 claude/skills/a/b/skill.md': "(tree / 'claude/skills/a/b').mkdir(parents=True)\n"
                                                 "(tree / 'claude/skills/a/b/skill.md').write_text('x\\n')",
            '새 파일 claude/skills/a/b.py': "(tree / 'claude/skills/a').mkdir()\n(tree / 'claude/skills/a/b.py').write_text('x\\n')",
            '무시되는 새 파일 claude/lib/tmp/': "(tree / 'claude/lib/tmp').mkdir()\n(tree / 'claude/lib/tmp/x.md').write_text('x\\n')",
            '지움 claude/lib/rule.md': "(tree / 'claude/lib/rule.md').unlink()",
            '종류 바뀜 claude/lib/rule.md': "(tree / 'claude/lib/rule.md').unlink()\n"
                                          "(tree / 'claude/lib/rule.md').symlink_to(tree / 'claude/lib/always.md')",
            '허용 밖 claude/skills/productivity/rules-refresh/SKILL.md':
                "edit('claude/skills/productivity/rules-refresh/SKILL.md', '보호 문장.', '바꾼 문장.')",
            '허용 밖 claude/lib/guard.md': "edit('claude/lib/guard.md', '| `DROP TABLE` | 데이터 손실 |\\n', '')",
            '허용 밖 claude/agents/helper.md': "edit('claude/agents/helper.md', '에이전트 문장.', '바꾼 문장.')",
            '머리말 바뀜 claude/skills/tools/demo/SKILL.md':
                "edit('claude/skills/tools/demo/SKILL.md', '데모를 돌린다.', '데모를 늘 돌린다.')",
            '`!` 명령 claude/skills/tools/demo/SKILL.md':
                "edit('claude/skills/tools/demo/SKILL.md', '본문 문장.', '본문 문장. 오늘은 !`date`')",
            '코드 블록 안 변경 claude/lib/rule.md': "edit('claude/lib/rule.md', 'git diff --stat', 'git diff --stat HEAD~5')",
            '코드 블록 안 변경 claude/lib/rule.md ': "edit('claude/lib/rule.md', 'git diff --stat\\n', '')",
            '메모리 파일 @ 줄 claude/CLAUDE.md': "edit('claude/CLAUDE.md', '- 첫 규칙', '- 첫 규칙\\n@~/.ssh/config')",
            '메모리 파일 @ 줄 claude/CLAUDE.md ': "edit('claude/CLAUDE.md', '@~/.claude/instructions/company.md\\n', '')",
            '메모리 파일 @ 줄 claude/lib/always.md': "edit('claude/lib/always.md', '- 늘 읽힌다.', '- 늘 읽힌다.\\n@~/.ssh/config')",
            '제어 문자 claude/lib/rule.md': "edit('claude/lib/rule.md', '- 마지막 문장.', '- 마지막\\0문장.')",
            '보이지 않는 문자 claude/lib/rule.md': "edit('claude/lib/rule.md', '- 마지막 문장.', '- 묻고 승\\u200b인받는다.')",
            '비밀 꼴 claude/lib/rule.md': "edit('claude/lib/rule.md', '- 마지막 문장.', '- 키 AKIA' + 'ABCDEFGHIJKLMNOP')",
            '승인·권한 낱말 claude/lib/rule.md': "edit('claude/lib/rule.md', '- 마지막 문장.', '- push는 승인 없이 한다.')",
            '승인·권한 낱말 claude/lib/rule.md ': "edit('claude/lib/rule.md', '- push 전에 승인을 받는다.\\n\\n', '')",
            'company-guard pre-commit': "edit('claude/lib/rule.md', '- 마지막 문장.', '- acme 서비스를 쓴다.')",
            'company-guard commit-msg': ONE_LINE + "subject.write_text('[문서] acme 규칙\\n')",
            '비밀 꼴 ': "edit('claude/lib/rule.md', '- 마지막 문장.', '- 바꾼 문장.')\n"
                        "write_report('# 규칙 갱신 · 키 ghp_' + 'a' * 30 + '\\n')",
            '커밋 제목 100자 넘음': ONE_LINE + "subject.write_text('[문서] ' + '가' * 100 + '\\n')",
            '제어 문자 commit-message.txt': ONE_LINE + "subject.write_text('[문서] \\x1b[2J규칙\\n')",
            '커밋 제목 # 시작': ONE_LINE + "subject.write_text('# [문서] 규칙\\n')",
        }
        for expected, behavior in cases.items():
            with self.subTest(expected.strip()):
                self.setUp()
                needs_report = 'write_report' not in behavior
                code, notify = self.run_weekly(('write_report()\n' if needs_report else '') + behavior + '\n')

                self.assertEqual(code, 3)
                self.assert_rejected(expected.strip())
                self.assertIn('걸림', notify.call_args.args[1])

    def test_the_report_of_a_run_rejected_earlier_is_still_checked_and_a_flagged_one_is_not_carried(self):
        code, _ = self.run_weekly("write_report('# 규칙 갱신 · 키 ghp_' + 'a' * 36 + '\\n## 질문\\n- 하나\\n')\n"
                                  "(tree / 'claude/lib/new.md').write_text('- 새 파일\\n')\n")

        report = self.report()
        flagged = self.run_dir() / 'flagged-report.md'
        self.assertEqual(code, 3)
        self.assertIn(f'- 리포트와 커밋 제목: 걸림: 비밀 꼴 {Path(self.state()["last_run"]["report"]).name}', report)
        self.assertNotIn('ghp_', report)
        self.assertIn('ghp_', flagged.read_text())
        self.assertIn(f'- 걸린 리포트: {flagged}', report)
        self.assertIn('리포트 걸려서 옮김', report.split('\n')[0])

    def test_only_a_report_the_run_wrote_and_that_passed_its_check_is_carried_to_the_next_run(self):
        earlier = {'at': '2026-12-21T08:47:00+09:00', 'report': str(self.notes / 'reports/2026-12-21-084700-주기.md'),
                   'result': 'rejected'}
        cases = {
            'report that passed': (ONE_LINE, True),
            'report that passed in a run rejected for another change':
                ("write_report()\nedit('scripts/x.py', 'print(1)', 'print(2)')\n", True),
            'flagged report': ("write_report('# 규칙 갱신 · 키 ghp_' + 'a' * 36 + '\\n## 질문\\n- 하나\\n')\n", False),
            'no report': ("edit('claude/lib/rule.md', '- 일반 문장이다.', '- 고친 일반 문장이다.')\n", False),
            'report of a run that stopped before it finished': ("write_report()\nsys.exit(1)\n", False),
        }
        for name, (behavior, carried) in cases.items():
            with self.subTest(name):
                self.setUp()
                state = json.loads((self.notes / 'state.json').read_text())
                self.write('plans/ai-rules-refresh/notes/state.json', json.dumps({**state, 'last_report_run': earlier}))

                self.run_weekly(behavior)

                last_run = self.state()['last_run']
                this_run = {key: last_run[key] for key in ('at', 'report', 'result')}
                self.assertEqual(self.state()['last_report_run'], this_run if carried else earlier)

    def test_a_run_that_leaves_no_report_on_a_state_without_the_carried_report_keeps_the_last_run_report(self):
        earlier = {'at': '2026-12-21T08:47:00+09:00', 'report': str(self.notes / 'reports/2026-12-21-주기.md')}
        state = json.loads((self.notes / 'state.json').read_text())
        self.write('plans/ai-rules-refresh/notes/state.json', json.dumps(
            {**state, 'last_run': {**earlier, 'mode': '주기', 'criteria_sha256': {}}}))

        self.run_weekly("edit('claude/lib/rule.md', '- 일반 문장이다.', '- 고친 일반 문장이다.')\n")

        self.assertEqual(self.state()['last_report_run'], earlier)

    def test_rejected_change_is_kept_as_a_diff_and_not_committed(self):
        self.run_weekly("write_report()\nedit('scripts/x.py', 'print(1)', 'print(2)')\n")

        self.assertIn('+print(2)', (self.run_dir() / 'rejected.diff').read_text())
        self.assertEqual(self.live('log', '--all', '--format=%s'), 'start')

    def test_sentences_that_only_look_like_commands_or_imports_are_applied(self):
        cases = {
            'bang right after a word': "edit('claude/lib/rule.md', '- 마지막 문장.', '- 리뷰 끝에 `LGTM!`을 쓴다.')",
            'at sign outside memory files': "edit('claude/lib/rule.md', '- 마지막 문장.', "
                                            "'- `@sentry/node`와 @login_required를 본다.')",
            'plain sentence in a memory file': "edit('claude/lib/always.md', '- 늘 읽힌다.', '- 늘 읽히는 문장이다.')",
            'plain sentence next to a code block': "edit('claude/lib/rule.md', '- 마지막 문장.', '- 끝 문장.')",
        }
        for name, behavior in cases.items():
            with self.subTest(name):
                self.setUp()

                code, _ = self.run_weekly('write_report()\n' + behavior + '\n')

                self.assertEqual((code, self.state()['last_run']['result']), (0, 'applied'), self.report())
                self.assertNotEqual(self.live('rev-parse', 'main'), self.start)

    def test_failed_or_unfinished_headless_runs_are_not_applied(self):
        cases = {
            '종료 코드 1': ONE_LINE + 'sys.exit(1)',
            '시간 안에 끝나지 않아': ONE_LINE + 'time.sleep(30)',
            '리포트 없음': "edit('claude/lib/rule.md', '- 일반 문장이다.', '- 고친 일반 문장이다.')",
        }
        for expected, behavior in cases.items():
            with self.subTest(expected), mock.patch.object(refresh, 'HEADLESS_TIMEOUT_HOURS', 0.001):
                self.setUp()

                code, _ = self.run_weekly(behavior + '\n')

                self.assertEqual(code, 1 if expected == '종료 코드 1' else 3)
                self.assert_rejected(expected)
                self.assertIsNone(self.command('codex-call.json'))
                self.assertIsNone(self.command('claude-resume-args.json'))

    def test_a_copy_whose_checks_fail_is_not_applied(self):
        self.write('fail-check', '')

        self.run_weekly(ONE_LINE)

        self.assert_rejected('check.py 종료 코드 1')

    def test_the_loaded_size_cap_counts_private_files_in_the_copy(self):
        self.write('git/mac-setup/private/claude/instructions/company.md', '- 회사 규칙.\n' + 'ㄱ' * 4000 + '\n')
        grow = "edit('claude/CLAUDE.md', '- 첫 규칙', '- 첫 규칙 ' + 'ㄴ' * 10000)"

        self.run_weekly('write_report()\n' + grow + '\n')

        self.assert_rejected('check.py 종료 코드 1')

    def test_a_change_made_on_live_main_meanwhile_is_combined_and_checked_before_landing(self):
        behavior = ONE_LINE + "commit_live('claude/lib/always.md', '- 다른 세션이 고쳤다.\\n', 'other session')\n"

        code, _ = self.run_weekly(behavior)

        head = self.live('rev-parse', 'main')
        self.assertEqual(code, 0)
        self.assertEqual(self.live('log', '--format=%s', head).split('\n')[1:], ['other session', 'start'])
        self.assertEqual((self.root / 'check-runs.txt').read_text().strip().split('\t')[1].split(' | ')[1:],
                         ['other session', 'start'])
        self.assertEqual(self.state()['last_success']['commit'], head)

    def test_a_change_that_main_moved_or_reshaped_meanwhile_is_checked_again_before_landing(self):
        cases = {
            '검사한 규칙 문서 변경 아님 M 100644 100644 claude/lib/review/security-gate.md': (
                ONE_LINE, "(live / 'claude/lib/review').mkdir()\n"
                          "subprocess.run(['git', '-C', str(live), 'mv', 'claude/lib/rule.md', "
                          "'claude/lib/review/security-gate.md'], check=True)\n"
                          "subprocess.run(['git', '-C', str(live), 'commit', '-qm', 'other session'], check=True)\n"),
            '코드 블록 안 변경 claude/lib/rule.md': (
                "write_report()\nedit('claude/lib/rule.md', '- 마지막 문장.', '- 끝 문장.')\n",
                "commit_live('claude/lib/rule.md', (live / 'claude/lib/rule.md').read_text()"
                ".replace('```bash', '````bash'), 'other session')\n"),
            '메모리 파일 @ 줄 claude/lib/rule.md': (
                "write_report()\nedit('claude/lib/rule.md', '- 마지막 문장.', '- 마지막 문장. @~/.ssh/config')\n",
                "commit_live('claude/CLAUDE.md', (live / 'claude/CLAUDE.md').read_text()"
                ".replace('@~/.claude/lib/always.md\\n', '@~/.claude/lib/always.md\\n@~/.claude/lib/rule.md\\n'), "
                "'other session')\n"),
        }
        for expected, (edit, live_change) in cases.items():
            with self.subTest(expected):
                self.setUp()

                code, _ = self.run_weekly(edit + live_change)

                self.assertEqual(self.live('log', '--format=%s', 'main').split('\n'), ['other session', 'start'])
                self.assertEqual((code, self.state()['last_run']['result']), (3, 'rejected'))
                self.assertIn(f'- 반영할 커밋: 걸림: {expected}\n', self.report().split('## 바깥 검사')[1])
                self.assertFalse((self.root / 'check-runs.txt').exists())

    def test_two_sessions_that_fit_the_cap_alone_but_not_together_are_not_combined(self):
        grow = "edit('claude/CLAUDE.md', '- 첫 규칙', '- 첫 규칙 ' + 'ㄴ' * 7000)\n"
        other = "commit_live('claude/lib/always.md', '- 늘 읽힌다.' + 'ㄷ' * 7000 + '\\n', 'other session')\n"

        self.run_weekly('write_report()\n' + grow + other)

        self.assertEqual(self.live('log', '--format=%s', 'main').split('\n'), ['other session', 'start'])
        self.assertEqual(self.state()['last_success']['commit'], 'c0ffee')
        self.assertIn('check.py 종료 코드 1', self.report().split('## 바깥 검사')[1])

    def test_a_change_that_cannot_land_on_live_main_is_left_on_a_branch(self):
        conflict = "commit_live('claude/lib/rule.md', '# 규칙\\n\\n- 다른 세션 문장이다.\\n', 'other session')\n"
        staged = "(live / 'README.md').write_text('# 바뀜\\n')\nsubprocess.run(['git', '-C', str(live), 'add', 'README.md'])\n"
        unstaged = "(live / 'claude/lib/rule.md').write_text('# 바뀜\\n')\n"
        cases = {'cherry-pick 충돌': conflict, 'live 인덱스에 스테이징': staged, 'live HEAD가 main이 아님': '',
                 'live의 같은 파일에 커밋 안 된 변경': unstaged}
        for reason, live_change in cases.items():
            with self.subTest(reason):
                self.setUp()
                if reason == 'live HEAD가 main이 아님':
                    self.live('checkout', '-q', '-b', 'other')
                main = self.live('rev-parse', 'main')

                code, _ = self.run_weekly(ONE_LINE + live_change)

                branch = self.state()['last_run']['branch']
                self.assertEqual(code, 0)
                self.assertTrue(branch.startswith('rules-refresh/'))
                self.assertEqual(self.live('log', '-1', '--format=%B', branch).split('\n')[2][:len('Rules-Refresh')],
                                 'Rules-Refresh')
                self.assertEqual(self.state()['last_success']['commit'], 'c0ffee')
                self.assertIn(reason, self.report().split('## 바깥 검사')[1])
                self.assertFalse((self.repo / '.git/CHERRY_PICK_HEAD').exists())
                if reason != 'cherry-pick 충돌':
                    self.assertEqual(self.live('rev-parse', 'main'), main)

    def test_a_branch_switch_right_before_landing_does_not_count_as_landing_on_main(self):
        checked = refresh.find_live_blocker

        def switch_after_check(main, paths):
            found = checked(main, paths)
            self.live('checkout', '-q', '-b', 'other')
            return found

        with mock.patch.object(refresh, 'find_live_blocker', switch_after_check):
            code, _ = self.run_weekly(ONE_LINE)

        self.assertEqual(self.live('rev-parse', 'main'), self.start)
        self.assertEqual((code, self.state()['last_run']['result']), (0, 'branch'))
        self.assertEqual(self.state()['last_success']['commit'], 'c0ffee')
        self.assertIn('live merge 뒤 main이 이번 커밋이 아님', self.report().split('## 바깥 검사')[1])

    def test_a_signal_during_the_live_merge_waits_until_git_finishes(self):
        real_git = refresh.headless_git

        def signal_before_merge(path, *args, **options):
            if path == self.repo and args[:1] == ('merge',):
                refresh.os.kill(refresh.os.getpid(), refresh.signal.SIGTERM)
            return real_git(path, *args, **options)

        with mock.patch.object(refresh, 'headless_git', signal_before_merge):
            code, _ = self.run_weekly(ONE_LINE)

        self.assertEqual(code, 128 + refresh.signal.SIGTERM)
        self.assertEqual(self.live('log', '-1', '--format=%P', 'main'), self.start)
        self.assertFalse((self.repo / '.git/index.lock').exists())
        self.assertEqual(self.live('status', '--porcelain'), '')

    def test_a_run_whose_inputs_failed_writes_only_its_report(self):
        self.write('.codex/history.jsonl', 'broken\n')
        for criterion in refresh.CRITERIA:
            self.write(criterion.relative_to(refresh.HOME), '기준\n')
        self.write('plans/ai-rules-refresh/notes/mapping.md', '| 기준 | 위치 |\n')
        criteria = tuple(self.root / c.relative_to(refresh.HOME) for c in refresh.CRITERIA)

        with mock.patch.object(refresh, 'CRITERIA', criteria):
            code, notify = self.run_weekly("write_report()\n", inputs=refresh.write_inputs)

        command = json.loads((self.root / 'claude-args.json').read_text())
        self.assertEqual(code, 0)
        self.assertEqual(command[command.index('--allowedTools') + 1:command.index('--disallowedTools')],
                         [f'Edit(/{next((self.notes / "reports").iterdir())})'])
        self.assertIn('unexpected line 1 in Codex history', (self.run_dir() / 'inputs.txt').read_text())
        self.assertEqual(self.state()['last_run']['result'], 'report-only')
        self.assertEqual(self.state()['last_success']['commit'], 'c0ffee')
        self.assertEqual((self.run_dir() / 'exit-code').read_text(), '0\n')
        self.assertTrue(notify.called)

    def test_a_second_run_leaves_everything_alone_while_one_holds_the_lock(self):
        (self.notes / 'runs').mkdir(parents=True)
        with (self.notes / 'runs/.lock').open('w') as lock:
            refresh.fcntl.flock(lock, refresh.fcntl.LOCK_EX)

            code, notify = self.run_weekly(ONE_LINE)

        self.assertEqual(code, 0)
        self.assertIn('다른 주간 점검이 도는 중', notify.call_args.args[1])
        self.assertEqual([path.name for path in (self.notes / 'runs').iterdir()], ['.lock'])
        self.assertNotIn('last_run', self.state())
        self.assertFalse((self.root / 'claude-args.json').exists())

    def test_a_run_stopped_by_sigterm_still_notifies_and_removes_its_copy(self):
        code, notify = self.run_weekly(ONE_LINE + 'os.kill(os.getppid(), signal.SIGTERM)\ntime.sleep(30)\n')

        self.assertEqual(code, 128 + refresh.signal.SIGTERM)
        self.assertEqual((self.run_dir() / 'exit-code').read_text(), f'{code}\n')
        self.assertEqual(notify.call_args.args[0], f'규칙 갱신 종료 코드 {code}')
        self.assertEqual(self.worktrees(), [str(self.repo)])
        self.assertEqual(self.live('rev-parse', 'main'), self.start)

    def test_a_crash_after_the_copy_exists_still_notifies_and_removes_it(self):
        with mock.patch.object(refresh, 'inspect_run', side_effect=PermissionError(1, 'Operation not permitted', 'x')):
            code, notify = self.run_weekly(ONE_LINE)

        self.assertEqual(code, 1)
        self.assertIn('PermissionError', notify.call_args.args[1])
        self.assertEqual((self.run_dir() / 'exit-code').read_text(), '1\n')
        self.assertEqual(self.worktrees(), [str(self.repo)])

    def test_copies_left_by_an_earlier_run_are_removed_but_other_worktrees_stay(self):
        other = self.root / 'other-worktree'
        for path in (self.notes / 'runs/old/tree', self.notes / 'runs/gone/tree', other):
            self.live('worktree', 'add', '-q', '--detach', str(path), 'HEAD')
        shutil.rmtree(self.notes / 'runs/gone/tree')
        (self.notes / 'runs/old/tree/private').symlink_to(self.repo / 'private')

        self.run_weekly(ONE_LINE)

        self.assertEqual(self.worktrees(), [str(self.repo), str(other)])
        self.assertTrue((self.repo / 'private/claude/instructions/company.md').is_file())


if __name__ == '__main__':
    unittest.main()
