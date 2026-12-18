import contextlib
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

import review_bot
import review_sources


class SourceToolsTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        self.notes = root / 'notes'
        self.notes.mkdir()
        (self.notes / 'INDEX.md').write_text('current notes')
        self.repos = root / 'repos'
        self.repos.mkdir()
        self.remote = root / 'remote'
        self.remote.mkdir()
        self.git('init', '-qb', 'main')
        (self.remote / 'rate.tf').write_text('rate = 1')
        (self.remote / '.github/workflows').mkdir(parents=True)
        (self.remote / '.github/workflows/check.yml').write_text('name: check')
        (self.remote / '.env.local').write_text('protected')
        (self.remote / 'credentials.yml').write_text('protected')
        (self.remote / 'config.py').write_text('-----BEGIN PRIVATE KEY-----')
        (self.remote / 'link.txt').symlink_to(self.notes / 'INDEX.md')
        self.git('add', '.')
        self.git('commit', '-qm', 'base')
        self.git('tag', 'schema@1.0.20')
        self.git('branch', 'release')
        self.git('clone', '-q', str(self.remote), str(self.repos / 'schema'))
        real_git = review_bot.git
        def git(clone, *args, **kwargs):
            if args == ('remote', 'get-url', 'origin'):
                if clone == self.repos / 'schema':
                    return subprocess.CompletedProcess(args, 0, 'git@github.com:acme/schema.git\n', '')
                if clone == self.repos / 'new-schema':
                    return subprocess.CompletedProcess(args, 0, 'git@github.com:acme/new-schema.git\n', '')
            return real_git(clone, *args, **kwargs)
        for name, value in [('git', mock.Mock(side_effect=git)),
                            ('clone_path', lambda repo: self.repos / repo.split('/')[1])]:
            patcher = mock.patch.object(review_bot, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.config = {'knowledge': str(self.notes), 'allowed_owners': ['Acme']}

    def git(self, *args):
        return subprocess.run(['/usr/bin/git', '-C', str(self.remote), '-c', 'core.hooksPath=/dev/null',
                               '-c', 'user.name=Example', '-c', 'user.email=example@example.invalid',
                               '-c', 'commit.gpgSign=false', *args], capture_output=True, text=True, check=True)

    def session(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        return review_sources.Sources(self.config, stack)

    def test_operational_count_uses_only_configured_app_and_returns_no_lines(self):
        self.config['log_target'] = {'namespace': 'widgets', 'app': 'api', 'url': 'https://logs.example'}
        with mock.patch.object(review_sources, 'urlopen') as fetch:
            fetch.return_value.__enter__.return_value.read.return_value = json.dumps({
                'status': 'success', 'data': {'resultType': 'vector', 'result': [
                    {'metric': {'extra': 'private'}, 'value': [10, '3']}]}}).encode()
            result = self.session().call('count_logs', {'minutes': '10', 'contains': 'ListWidgets'})
        self.assertEqual(result, {'count': 3})
        self.assertTrue(fetch.call_args.args[0].full_url.startswith('https://logs.example/loki/api/v1/query?'))

    def test_only_safe_values_reach_the_reviewer(self):
        self.config['log_target'] = {'namespace': 'widgets', 'app': 'api', 'url': 'https://logs.example',
                                     'safe_flags': ['summary']}
        values = [['10', json.dumps({'request_name': 'ListWidgetsRequest', 'level': 'info',
                  'msg': 'secret@example.com', 'peer': 'secret', 'body': {'summary': True, 'token': 'secret',
                  'user_ids': [123], 'secret': {'password': 'secret'}}})], ['11', 'secret text']]
        with mock.patch.object(review_sources, 'urlopen') as fetch:
            fetch.return_value.__enter__.return_value.read.return_value = json.dumps({
                'status': 'success', 'data': {'resultType': 'streams', 'result': [
                    {'stream': {'id': 'secret'}, 'values': values}]}}).encode()
            result = self.session().call('read_logs', {'minutes': '10', 'contains': 'ListWidgets'})
        self.assertNotIn('secret', json.dumps(result))
        self.assertNotIn('123', json.dumps(result))
        self.assertEqual(result['rows'][0]['body'], {'summary': True})
        self.assertEqual(result['skipped'], 1)

    def test_unconfigured_session_rejects_log_queries(self):
        with self.assertRaises(ValueError):
            self.session().call('count_logs', {'minutes': '10', 'contains': 'ok'})

    def test_no_custom_log_query_or_tenant(self):
        self.config['log_target'] = {'namespace': 'widgets', 'app': 'api', 'url': 'https://logs.example'}
        for args in [{'contains': 'ok" | json'}, {'namespace': 'other'}, {'minutes': '1441'}, {'true_flag': 'secret'}]:
            with self.assertRaises(ValueError):
                self.session().call('read_logs', {'minutes': '10', 'contains': 'ListWidgets', **args})

    def test_default_branch_is_fast_forwarded_locally_before_it_is_read(self):
        (self.remote / 'rate.tf').write_text('rate = 2')
        self.git('commit', '-qam', 'advance')
        result = self.session().call('read_file', {'source': 'git/schema', 'path': 'rate.tf'})
        self.assertEqual(result['rows'], ['rate = 2'])
        local = subprocess.run(['/usr/bin/git', '-C', str(self.repos / 'schema'), 'rev-parse', 'main'],
                               capture_output=True, text=True).stdout.strip()
        self.assertEqual(result['revision'], local)
        self.assertEqual((self.repos / 'schema/rate.tf').read_text(), 'rate = 2')

    def test_pins_each_remote_ref_on_first_use_and_reads_current_local_notes(self):
        session = self.session()
        read = lambda **ref: session.call('read_file', dict(source='git/schema', path='rate.tf', **ref))
        default = read()
        (self.remote / 'rate.tf').write_text('rate = 2')
        self.git('commit', '-qam', 'advance')
        self.git('branch', '-f', 'release', 'main')
        self.assertEqual(read(), default)
        self.assertEqual(read(branch='release')['rows'], ['rate = 2'])
        self.assertEqual(read(tag='schema@1.0.20')['rows'], ['rate = 1'])
        next_run = self.session()
        self.assertEqual(next_run.call('read_file', {'source': 'git/schema', 'path': 'rate.tf'})['rows'], ['rate = 2'])
        (self.notes / 'INDEX.md').write_text('new notes')
        self.assertEqual(session.call('read_file', {'source': 'knowledge', 'path': 'INDEX.md'})['rows'], ['new notes'])
        self.git('tag', '-d', 'schema@1.0.20')
        with self.assertRaises(subprocess.CalledProcessError):
            next_run.call('read_file', {'source': 'git/schema', 'path': 'rate.tf', 'tag': 'schema@1.0.20'})

    def test_catalog_blocks_unregistered_paths_secrets_and_symbolic_links(self):
        (self.repos / 'link').symlink_to(self.remote, target_is_directory=True)
        for name, origin in [('thirdparty', 'https://github.com/other/thirdparty.git'),
                             ('renamed', 'git@github.com:acme/different.git'),
                             ('lookalike', 'https://github.com.example.org/acme/lookalike')]:
            clone = self.repos / name
            self.git('clone', '-q', str(self.remote), str(clone))
            self.git('-C', str(clone), 'remote', 'set-url', 'origin', origin)
        (self.notes / 'link.md').symlink_to(self.remote / 'rate.tf')
        session = self.session()
        self.assertEqual(session.call('list_sources', {}), ['git/schema', 'knowledge'])
        self.assertEqual(session.call('find_files', {'source': 'git/schema'})['rows'],
                         ['.github/workflows/check.yml', 'config.py', 'rate.tf'])
        for source, path in [('knowledge', 'link.md'), ('knowledge', '../remote/rate.tf'),
                             ('git/schema', '.env.local'), ('git/schema', 'config.py'),
                             ('git/schema', 'link.txt')]:
            with self.subTest(source=source, path=path), self.assertRaises(ValueError):
                session.call('read_file', {'source': source, 'path': path})

    def test_stdio_returns_verified_revision_and_tool_error_for_missing_ref(self):
        messages = [{'method': 'initialize', 'params': {'protocolVersion': '2025-06-18'}},
                    {'method': 'tools/list'},
                    {'method': 'tools/call', 'params': {'name': 'read_file', 'arguments': {
                        'source': 'git/schema', 'path': 'rate.tf', 'tag': 'schema@1.0.20'}}},
                    {'method': 'tools/call', 'params': {'name': 'read_file', 'arguments': {
                        'source': 'git/schema', 'path': 'rate.tf', 'tag': 'deleted'}}}]
        reader = io.StringIO(''.join(json.dumps(dict(m, id=i, jsonrpc='2.0')) + '\n' for i, m in enumerate(messages)))
        writer = io.StringIO()
        review_sources.serve(self.config, reader, writer)
        replies = [json.loads(line)['result'] for line in writer.getvalue().splitlines()]
        self.assertEqual(replies[1]['tools'], review_sources.TOOLS)
        self.assertFalse(replies[2]['isError'])
        self.assertEqual(json.loads(replies[2]['content'][0]['text'])['revision'],
                         self.git('rev-parse', 'HEAD').stdout.strip())
        self.assertTrue(replies[3]['isError'])

    def test_missing_clone_is_scoped_to_the_configured_organization(self):
        def clone(*args, **kwargs):
            self.assertEqual(args[:3], ('repo', 'clone', 'Acme/new-schema'))
            self.assertEqual(args[3], str(self.repos / 'new-schema'))
            self.git('clone', '-q', str(self.remote), args[3])
        with mock.patch.object(review_bot, 'gh', side_effect=clone) as gh:
            session = self.session()
            for source in ('git/other/new-schema', 'git/../repo', 'git/-option'):
                with self.subTest(source=source), self.assertRaises(ValueError):
                    session.call('find_files', {'source': source})
            result = session.call('read_file', {'source': 'git/new-schema', 'path': 'rate.tf'})
            session.call('find_files', {'source': 'git/new-schema'})
        self.assertEqual(result['rows'], ['rate = 1'])
        gh.assert_called_once()

    def test_source_scope_follows_the_pr_owner_and_ignores_reviewer_account(self):
        config = self.notes / 'private.json'
        config.write_text(json.dumps(self.config))
        with mock.patch.object(review_sources, 'CONFIG', config):
            self.assertFalse(review_bot.source_servers('external/project'))
            server = review_bot.source_servers('ACME/project')['review_sources']
        self.assertEqual(server['args'], [str(Path(review_sources.__file__).resolve()), '--owner', 'ACME'])
        self.assertEqual(server['tools'], ['list_sources', 'find_files', 'read_file'])
