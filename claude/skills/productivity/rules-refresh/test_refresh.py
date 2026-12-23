import contextlib
import importlib.util
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock


SPEC = importlib.util.spec_from_file_location('refresh', Path(__file__).with_name('refresh.py'))
refresh = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(refresh)
CODEX_SINCE = refresh.datetime.datetime(2026, 12, 20, tzinfo=refresh.datetime.timezone.utc)


def node(oid, at, *parents):
    return {'commit': {'oid': oid, 'committedDate': at, 'messageHeadline': oid,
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
            'timelineItems': {'nodes': [{'createdAt': '2026-10-04T12:00:00Z'}]},
            'references': {'nodes': [{'source': reference} for reference in (
                {}, {'mergedAt': None}, {'mergedAt': '2026-10-08T00:00:00Z'},
                {'mergedAt': '2026-10-11T00:00:00Z', 'url': 'fix', 'mergeCommit': {'oid': 'fix1'}},
            )], 'pageInfo': {'hasNextPage': True}},
        }
        log = [{'group': 'mine', 'source': 'review-log', 'author': 'me', 'commit': 'a1',
                'at': refresh.to_utc('2026-10-01T05:00:00Z'), 'findings': [], 'body': ''},
               {'group': 'mine', 'source': 'review-log', 'author': 'me', 'commit': 'other-repo',
                'at': refresh.to_utc('2026-10-01T06:00:00Z'), 'findings': [], 'body': ''}]
        case = refresh.build_case('acme/shop', pr, 'me', {'helper': 'Team Bot'}, {'u#r2'}, None, log, {'m3': '++ 충돌 해결'})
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
              'comments': {'nodes': []}, 'timelineItems': {'nodes': []},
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
                                 AI_REVIEW_URLS=self.root / 'none'), \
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
            {'groups': {'mine': {'caught': 2, 'missed': 1, 'false_positive': 0}, 'bot': {'caught': 0, 'missed': 3, 'false_positive': 2}},
             'my_misses': [{'class': '탐지 공백'}], 'my_caught': [{'criterion': 'code.md:2. 정확성'}, {'criterion': 'code.md:2. 정확성'}]},
            {'groups': {'bot': {'caught': 1, 'missed': 0, 'false_positive': 1}, 'human': {}}, 'my_misses': [], 'my_caught': []},
        ]
        self.assertEqual(refresh.tally_judged(judged).split('\n'), [
            'PR 2개', '| 묶음 | 리뷰한 PR | 잡은 것 | 놓친 것 | 헛짚은 것 |', '|---|---|---|---|---|',
            '| 내 리뷰 | 1 | 2 | 1 | 0 |', '| 리뷰봇 | 2 | 1 | 3 | 3 |', '| 사람 리뷰 | 0 | 0 | 0 | 0 |',
            '내가 놓친 것: 맥락 밖 0 · 찾고 버림 0 · 지식 공백 0 · 탐지 공백 1', '잡은 리뷰 기준: code.md:2. 정확성 2'])

    def test_reviews_split_into_mine_bot_and_human(self):
        markers = {'helper-account': ('Bot Review', 'Second Bot')}
        cases = [
            (account('coderabbitai', 'Bot'), 'summary', False, 'bot'),
            (account('helper-account'), 'Bot Review result', False, 'bot'),
            (account('helper-account'), 'looks good', False, 'human'),
            (account('writer'), 'self note', False, None),
            (account('writer'), '셀프 리뷰했습니다.', True, 'mine'),
            (account('me'), 'LGTM!', True, 'mine'),
            (account('me'), 'LGTM!', False, 'human'),
        ]
        for who, body, ai_review, group in cases:
            self.assertEqual(refresh.classify(who, body, 'writer', markers, ai_review), group, (who, ai_review))

    def test_my_review_records_are_read_from_logs_html_and_bot_table(self):
        self.write('plans/topic/notes/review-log.md', '\n'.join([
            '# 리뷰 기록', '', '## 2026-10-20 me/fix-total 전체 1111111..2222222', '끝 커밋: 3333333',
            '- AUTO-FIXED · app/total.py:12 · 합계가 음수일 때 0으로 바꿨다',
            '- 남김 · app/view.py:3 · 기존 꼴과 같다', '', '## 2026-10-21 다른 문서 검증', '- 남김 · x · y', '']))
        logs = refresh.read_review_logs(self.root / 'plans')
        self.assertEqual([(e['commit'], len(e['findings'])) for e in logs['me/fix-total']], [('2222222', 2)])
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
        self.write('pr_reviews/shop/9/review.html', '<div class="eyebrow">PR 리뷰 리포트 · acme/shop</div>'
                   '<footer>대상 커밋 <code>fe62d8e4</code></footer>')
        html_reviews = refresh.read_review_html(self.root / 'pr_reviews', {'shop': 'acme'})
        review = html_reviews[('acme/shop', 7)]
        self.assertEqual((review['commit'], review['findings']),
                         ('abcdef12', [{'severity': 'CRITICAL', 'path': 'app/pay.py:9', 'text': '환불 합계가 paid를 넘는다.'}]))
        self.assertEqual((html_reviews[('acme/shop', 8)]['commit'], [f['text'] for f in html_reviews[('acme/shop', 8)]['findings']]),
                         (None, ['굵은 글씨 없는 설명', '이름이 다르다']))
        self.assertEqual(html_reviews[('acme/shop', 9)]['commit'], 'fe62d8e4')
        self.write('pr_reviews/shop/10/review.html', '<div class="eyebrow">PR 리뷰 리포트 · acme/shop</div>'
                   '<p>다른 저장소 origin/HEAD 3f6d4aa3 기준</p><footer>2026-10-06 15:13 KST · head 8e1b902 · 외부 저장</footer>')
        self.assertEqual(refresh.read_review_html(self.root / 'pr_reviews', {})[('acme/shop', 10)]['commit'], '8e1b902')
        bots = self.write('bots.md', '## 봇\n\n## 봇 리뷰 판별\n\n| 계정 | 본문 표식 |\n|---|---|\n'
                          '| `one`, `two` | `Team Bot` |\n| `two` | `둘째 봇`, `셋째 봇` |\n\n## 다음\n| `x` | `y` |\n')
        self.assertEqual(refresh.read_bot_markers(bots),
                         {'one': ('Team Bot',), 'two': ('Team Bot', '둘째 봇', '셋째 봇')})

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

    def home_for_inputs(self, loaded_size_script):
        for criterion in refresh.CRITERIA:
            self.write(criterion.relative_to(refresh.HOME), f'{criterion.stem} 기준\n')
        notes = Path('plans/ai-rules-refresh/notes')
        self.write(notes / 'state.json', json.dumps({
            'last_success': {'at': '2026-12-01T08:00:00+09:00', 'criteria_sha256': 'c0ffee'},
            'pr_eval': {'month': '2000-01'}}))
        self.write(notes / 'mapping.md', '| 기준 | 위치 |\n')
        repo = Path('git/mac-setup')
        self.write(repo / 'scripts/check-loaded-size.py', loaded_size_script)
        for name in ('lib/x/rule.md', 'lib/x/.env', 'lib/y_token.md', 'skills/s/SKILL.md', 'instructions/i.md'):
            self.write(repo / 'private/claude' / name, f'{name}\n')
        self.write('.claude/projects/repo/memory/feedback_new.md', 'new\n')
        old = self.write('.claude/projects/repo/memory/feedback_old.md', 'old\n')
        moment = refresh.parse_time('2026-11-01T00:00:00+09:00').timestamp()
        refresh.os.utime(old, (moment, moment))
        return mock.patch.multiple(refresh, HOME=self.root, NOTES=self.root / notes, REPO=self.root / repo,
                                   CRITERIA=tuple(self.root / c.relative_to(refresh.HOME) for c in refresh.CRITERIA))

    def test_periodic_run_leaves_command_outputs_and_copies_in_the_run_folder_and_goes_on_when_inputs_fails(self):
        self.write('.codex/history.jsonl', 'broken\n')
        prompts = []

        def headless(command, *args):
            prompts.append(' '.join(command))
            return 0

        with self.home_for_inputs('print("합계 42자")\n'), mock.patch.object(refresh, 'git', return_value='abc\n'), \
                mock.patch.object(refresh, 'run_headless', side_effect=headless), \
                mock.patch.object(refresh, 'notify') as notify:
            refresh.run_periodic()

        run_dir, = (self.root / 'plans/ai-rules-refresh/notes/runs').iterdir()
        self.assertIn(str(run_dir), prompts[0])
        inputs = (run_dir / 'inputs.txt').read_text()
        self.assertRegex(inputs, r'^# state\.json last_success\.at 2026-12-01T08:00:00\+09:00\n'
                                 r'# state\.json last_success\.criteria_sha256 c0ffee\n# PR 대조 차례: \d{4}-\d{2}\n'
                                 r'# 종료 코드 1\n')
        self.assertIn('unexpected line 1 in Codex history', inputs)
        self.assertTrue((run_dir / 'metrics.txt').read_text().startswith('# 종료 코드 0\n{'))
        self.assertTrue((run_dir / 'usage.txt').read_text().startswith('# 종료 코드 1\n'))
        self.assertEqual((run_dir / 'loaded-size.txt').read_text(), '# 종료 코드 0\n합계 42자\n')
        copied = sorted(str(p.relative_to(run_dir)) for p in run_dir.rglob('*') if p.is_file() and p.suffix == '.md')
        criteria = sorted(f'criteria/{c.name}' for c in refresh.CRITERIA)
        self.assertEqual(copied, sorted(criteria + ['mapping.md', 'memory/repo/feedback_new.md', 'private/claude/instructions/i.md',
                                                    'private/claude/lib/x/rule.md', 'private/claude/skills/s/SKILL.md']))
        self.assertFalse((run_dir / 'private/claude/lib/x/.env').exists())
        self.assertEqual((run_dir / 'private/claude/lib/x/rule.md').read_text(), 'lib/x/rule.md\n')
        self.assertEqual((run_dir / 'exit-code').read_text(), '3\n')
        self.assertTrue(notify.called)

    def test_inputs_record_a_command_stopped_at_the_time_limit_and_write_the_other_outputs(self):
        run_dir = self.root / 'run'
        run_dir.mkdir()
        with self.home_for_inputs('import time\ntime.sleep(30)\n'), mock.patch.object(refresh, 'INPUT_TIMEOUT_SECONDS', 2):
            refresh.write_inputs(run_dir, refresh.datetime.datetime(2026, 12, 24), refresh.read_state())

        self.assertEqual((run_dir / 'loaded-size.txt').read_text(), '# 종료 코드 없음(2초 안에 끝나지 않아 멈춤)\n')
        self.assertTrue((run_dir / 'metrics.txt').read_text().startswith('# 종료 코드 0\n'))
        self.assertIn('# PR 대조 차례: 2026-11\n', (run_dir / 'inputs.txt').read_text())

    def test_pr_eval_is_due_when_last_month_has_no_record(self):
        cases = (({}, refresh.datetime.date(2026, 12, 24), '2026-11'),
                 ({'pr_eval': {'month': '2026-10'}}, refresh.datetime.date(2026, 12, 1), '2026-11'),
                 ({'pr_eval': {'month': '2026-11'}}, refresh.datetime.date(2026, 12, 31), None),
                 ({'pr_eval': {'month': '2026-11'}}, refresh.datetime.date(2027, 1, 5), '2026-12'))
        for state, today, due in cases:
            with self.subTest(state=state, today=today):
                self.assertEqual(refresh.find_due_pr_eval_month(state, today), due)

    def test_periodic_run_edits_only_tracked_rules_and_still_reads_the_rest(self):
        with mock.patch.object(refresh, 'NOTES', self.root), mock.patch.object(refresh, 'git', return_value='abc\n'), \
                mock.patch.object(refresh, 'write_inputs'), \
                mock.patch.object(refresh, 'run_headless', return_value=0) as headless, mock.patch.object(refresh, 'notify'):
            refresh.run_periodic()

        command = headless.call_args.args[0]
        allowed = command[command.index('--allowedTools') + 1:command.index('--disallowedTools')]
        outside_git = ('mac-setup/private/', '/.claude/')
        self.assertIn('Edit(~/git/mac-setup/claude/**)', allowed)
        self.assertEqual([rule for rule in allowed if rule.startswith(('Edit', 'Bash(/bin/cp'))
                          and any(place in rule for place in outside_git)], [])
        self.assertIn('Read(~/git/mac-setup/private/claude/lib/**)', allowed)
        self.assertIn('Read(~/.claude/projects/*/memory/**)', allowed)

    def test_periodic_run_may_not_edit_the_loaded_size_cap_and_reports_a_change_to_it(self):
        cap = self.write('repo/scripts/check-loaded-size.py', 'CAP = 13700\n')
        self.write('state.json', '{}')

        def raise_cap(*args):
            cap.write_text('CAP = 20000\n')
            return 0

        with mock.patch.multiple(refresh, NOTES=self.root, REPO=self.root / 'repo', CRITERIA=()), \
                mock.patch.object(refresh, 'git', return_value='abc\n'), mock.patch.object(refresh, 'write_inputs'), \
                mock.patch.object(refresh, 'run_headless', side_effect=raise_cap) as headless, \
                mock.patch.object(refresh, 'notify') as notify:
            refresh.run_periodic()

        self.assertIn('Edit(~/git/mac-setup/scripts/check-loaded-size.py)', headless.call_args.args[0])
        self.assertIn('보호 파일 변경 감지', notify.call_args.args[1])

    def test_periodic_run_that_crashes_still_notifies_and_leaves_an_exit_code(self):
        denied = PermissionError(1, 'Operation not permitted', '개발 방법론.md')
        with mock.patch.object(refresh, 'NOTES', self.root), mock.patch.object(refresh, 'git', return_value='abc\n'), \
                mock.patch.object(refresh, 'protected_digest', side_effect=denied), mock.patch.object(refresh, 'write_inputs'), \
                mock.patch.object(refresh, 'notify') as notify, contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(refresh.run_periodic(), 1)
        title, message = notify.call_args.args
        self.assertEqual(title, '규칙 갱신 종료 코드 1')
        self.assertIn('PermissionError', message)
        run_dir, = (self.root / 'runs').iterdir()
        self.assertEqual((run_dir / 'exit-code').read_text(), '1\n')


if __name__ == '__main__':
    unittest.main()
