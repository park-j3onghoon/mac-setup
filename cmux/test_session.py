import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


SCRIPT = Path(__file__).with_name('session.py')


class ShellTitleTests(unittest.TestCase):
    def test_html_command_keeps_directory_and_branch_in_cmux(self):
        directory = Path(__file__).resolve().parents[1] / 'mac'
        env = dict(os.environ, TERM='xterm-256color', CMUX_SURFACE_ID='here', CLAUDECODE='', CODEX_THREAD_ID='')
        command = """
            source ~/.oh-my-zsh/lib/termsupport.zsh
            git_current_branch() { print -r 'feature/docs' }
            source ./agent-shell.zsh
            cmux_shell_title
            omz_termsupport_preexec 'cmux-session --html report.html' 'cmux-session --html report.html'
        """

        result = subprocess.run(['zsh', '-fic', command], text=True, capture_output=True,
                                cwd=directory, env=env, timeout=5, check=True)

        self.assertEqual(result.stdout, '\033]2;mac - feature/docs\007')


class SessionTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.titles = self.root / 'titles.json'
        self.titles.write_text(json.dumps({'here': 'zsh', 'other': '기존 작업'}))
        self.report = self.root / 'my report.html'
        cmux = self.root / 'cmux'
        cmux.write_text('''#!/usr/bin/python3
import json, sys
from pathlib import Path

path = Path('titles.json')
titles = json.loads(path.read_text())
if sys.argv[1:] == ['--id-format', 'both', '--json', 'tree', '--all']:
    windows = []
    for key, title in titles.items():
        tab = dict(id=key, type='terminal', title=title)
        browser = dict(id='browser-' + key, type='browser', title='문서 정리')
        pane = dict(surfaces=[browser, tab])
        windows.append(dict(workspaces=[dict(id='ws-' + key, title=f'{key} <공간>', panes=[pane])]))
    print(json.dumps(dict(windows=windows)))
elif sys.argv[1] == 'rename-tab':
    key = sys.argv[sys.argv.index('--surface') + 1]
    assert sys.argv[sys.argv.index('--workspace') + 1] == 'ws-' + key
    titles[key] = sys.argv[sys.argv.index('--title') + 1]
    path.write_text(json.dumps(titles))
else:
    sys.exit(1)
''')
        cmux.chmod(0o755)

    def invoke(self, *args, surface='HERE', check=True):
        env = dict(os.environ, PATH=f'{self.root}:/usr/bin:/bin', CMUX_SURFACE_ID=surface)
        return subprocess.run([sys.executable, '-I', '-B', SCRIPT, *args], env=env, cwd=self.root,
                              text=True, capture_output=True, check=check, timeout=10)

    def test_only_first_session_uses_card_title_even_after_retry(self):
        self.invoke('검토', '--card', '문서 정리')
        self.invoke('수정', '--card', '문서 정리', surface='other')
        self.invoke('검토', '--card', '문서 정리')
        result = self.invoke('수정', '--card', '문서 정리', surface='other')

        self.assertEqual(json.loads(self.titles.read_text()), {'here': '문서 정리', 'other': '문서 정리 - 수정'})
        self.assertEqual(result.stdout.strip(), '문서 정리 - 수정')

    def test_same_subtask_in_third_session_gets_number(self):
        self.titles.write_text(json.dumps({'here': 'zsh', 'second': '설계 - 검토', 'first': '설계'}))

        result = self.invoke('검토', '--card', '설계')

        self.assertEqual(result.stdout.strip(), '설계 - 검토 (2)')

    def test_task_without_card_ignores_browser_title(self):
        result = self.invoke('문서 정리')

        self.assertEqual(result.stdout.strip(), '문서 정리')
        self.assertEqual(json.loads(self.titles.read_text())['here'], '문서 정리')

    def test_no_fallback_to_focused_tab(self):
        original = self.titles.read_bytes()

        for surface in ('', 'missing', 'browser-here'):
            with self.subTest(surface=surface):
                result = self.invoke('검토', surface=surface, check=False)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(self.titles.read_bytes(), original)

    def test_report_starts_with_real_tab_title_once_and_keeps_document_title(self):
        self.invoke('확인 <1> & 검토', '--card', '기존 작업')
        head = '<!doctype html><html><head><meta charset="utf-8"><title>보고 &amp; 질문</title>'
        body = '<script>const text = "<body>";</script></head><BODY class="doc">'
        content = '<h1>질문</h1><svg><title>그림</title></svg></BODY></html>'
        self.report.write_text(head + body + content)

        self.invoke('--html', self.report)
        first = self.report.read_bytes()
        self.invoke('--html', self.report)

        self.assertEqual(self.report.read_bytes(), first)
        html = self.report.read_text()
        name = '기존 작업 - 확인 &lt;1&gt; &amp; 검토'
        self.assertIn(f'<title>[{name}] 보고 &amp; 질문</title>', html)
        self.assertIn(body + '<div data-cmux-session', html)
        self.assertIn(f'>cmux 워크스페이스 <strong>here &lt;공간&gt;</strong>, 탭 <strong>{name}</strong></div>', html)
        self.assertEqual(html.count(name), 2)
        self.assertTrue(html.endswith(content))

    def test_report_with_implicit_body_keeps_metadata_before_session(self):
        head = '<!DOCTYPE html><meta charset=utf-8><style>p{color:black}</style>'
        self.report.write_text(head + '<p>설명</p>')

        self.invoke('--html', self.report, surface='other')

        html = self.report.read_text()
        self.assertTrue(html.startswith(head))
        self.assertIn('<title>[기존 작업]</title>', html)
        self.assertLess(html.index('data-cmux-session'), html.index('<p>설명</p>'))

    def test_relabel_after_rewrite_preserves_plain_text_and_original_title(self):
        self.report.write_text('<head><title>결과</title></head>첫 문장<p>설명</p>')
        self.invoke('--html', self.report)
        self.invoke('교정')

        self.invoke('--html', self.report)

        html = self.report.read_text()
        self.assertIn('<title>[교정] 결과</title>', html)
        self.assertIn('교정</strong></div>첫 문장<p>설명</p>', html)
        self.assertEqual(html.count('data-cmux-session'), 1)

    def test_report_labeled_before_workspace_names_gets_one_new_label(self):
        self.report.write_text('<head><title>[예전 이름] 결과</title></head><body>'
                               '<div data-cmux-session style="color:black">cmux 세션 <strong>예전 이름</strong></div>'
                               '<p>설명</p></body>')

        self.invoke('--html', self.report, surface='other')

        html = self.report.read_text()
        self.assertIn('<title>[기존 작업] 결과</title>', html)
        self.assertIn('cmux 워크스페이스 <strong>other &lt;공간&gt;</strong>, 탭 <strong>기존 작업</strong></div><p>설명</p>', html)
        self.assertNotIn('예전 이름', html)

    def test_only_local_html_reports_can_be_labeled(self):
        path = self.root / 'notes.txt'
        path.write_text('<body>참고</body>')

        result = self.invoke('--html', path, check=False)

        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(path.read_text(), '<body>참고</body>')

    def test_concurrent_sessions_take_distinct_titles(self):
        def start(surface):
            env = dict(os.environ, PATH=f'{self.root}:/usr/bin:/bin', CMUX_SURFACE_ID=surface)
            return subprocess.Popen([sys.executable, '-I', '-B', SCRIPT, '검토', '--card', '설계'],
                                    cwd=self.root, env=env, stdout=subprocess.PIPE, text=True)

        with start('here') as first, start('other') as second:
            titles = {proc.communicate(timeout=10)[0].strip() for proc in (first, second)}

        self.assertEqual(titles, {'설계', '설계 - 검토'})
        self.assertEqual(set(json.loads(self.titles.read_text()).values()), titles)
