import contextlib
import hashlib
import io
import json
import re
import shlex
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import copies

APP = 'com.example.app'
SERVICE_CLASS = 'com.example.app.ReaderService'
DATA = 'shared_prefs/settings.xml'
OTHER_SERVICE = 'other.reader/.Reader'
USER_SERVICE = f'{APP}/{SERVICE_CLASS}'
CONFIG = {'sdk': '/sdk', 'app': APP, 'service': SERVICE_CLASS, 'data': [DATA], 'model': None}


def service(name):
    return f'{APP}.{name}/{SERVICE_CLASS}'


class FakePhone:
    """adb 명령 문자열에 답하면서 깔린 앱, 앱 데이터, 보안 설정만 기억하는 가짜 폰이다."""

    def __init__(self):
        self.apps = {APP: {'apk_sha256': 'user-build', 'data': {DATA: b'<map>user keywords</map>'}, 'debuggable': True}}
        self.version = 'versionCode=8\nversionName=0.5.0'
        self.install_times = 'firstInstallTime=2026-12-07 17:19:48\nlastUpdateTime=2026-12-07 17:45:14\n'

        self.settings = {'enabled_accessibility_services': f'{OTHER_SERVICE}:{USER_SERVICE}',
                         'accessibility_enabled': '1'}
        self.apk_packages = {}
        self.calls = []
        self.answers = [
            (r'settings get secure (\w+)$', lambda found: self.settings[found[1]]),
            (r'settings put secure (\w+) (.+)$', self.put_setting),
            (r"dumpsys package (\S+) \| grep -E 'versionCode\|versionName\|firstInstallTime\|lastUpdateTime'$",
             lambda found: self.install_times + self.version),
            (r'dumpsys package (\S+) \| grep -m1 pkgFlags=$', self.package_flags),
            (r'dumpsys package (\S+) \| grep -m1 versionName$', lambda found: 'versionName=0.1.2'),
            (r'pm list packages --user 0$', lambda _: '\n'.join('package:' + name for name in self.apps)),
            (r'pm path (\S+)$', lambda found: f'package:/data/app/{found[1]}/base.apk'),
            (r'sha256sum /data/app/([^/]+)/base\.apk$',
             lambda found: self.apps[found[1]]['apk_sha256'] + '  base.apk'),
            (r'run-as (\S+) sha256sum (\S+)$', self.run_as(
             lambda found: hashlib.sha256(self.apps[found[1]]['data'][found[2]]).hexdigest() + '  ' + found[2])),
            (r'run-as (\S+) cat (\S+)$', self.run_as(lambda found: self.apps[found[1]]['data'][found[2]])),
            (r'run-as (\S+) sh -c (.+)$', self.write_data),
            (r'run-as (\S+) mkdir -p (\S+)$', lambda _: ''),
            (r'run-as (\S+) cat (\S+) \| run-as (\S+) sh -c (.+)$', self.copy_data),
            (r'am force-stop (\S+)$', lambda _: ''),
            (r'dumpsys accessibility$', self.accessibility_report),
        ]

    def package_flags(self, found):
        flags = 'DEBUGGABLE ' if self.apps[found[1]].get('debuggable') else ''
        return f'pkgFlags=[ {flags}HAS_CODE ]'

    def run_as(self, answer):
        def answered(found):
            if not self.apps[found[1]].get('debuggable'):
                raise SystemExit(f'adb failed: run-as: package not debuggable: {found[1]}')
            return answer(found)
        return answered

    def write_data(self, found):
        path = shlex.split(shlex.split(found[2])[0])[-1]
        self.apps[found[1]]['data'][path] = self.content
        return ''

    def adb(self, *arguments, timeout=30, content=None):
        self.content = content
        self.calls.append(arguments)
        if arguments[0] == 'install':
            apk = Path(arguments[1])
            self.apps[self.apk_packages[apk]] = {'apk_sha256': hashlib.sha256(apk.read_bytes()).hexdigest(), 'data': {},
                                                 'debuggable': True}
            return b'Success'
        if arguments[0] == 'uninstall':
            del self.apps[arguments[1]]
            return b'Success'
        for pattern, answer in self.answers:
            found = re.match(pattern, arguments[1])
            if found:
                answered = answer(found)
                return answered if isinstance(answered, bytes) else answered.encode()
        raise AssertionError('unexpected adb command: ' + arguments[1])

    def put_setting(self, found):
        self.settings[found[1]] = shlex.split(found[2])[0]
        return ''

    def play_build(self):
        self.apps[APP]['debuggable'] = False

    def copy_data(self, found):
        self.apps[found[3]]['data'][found[2]] = self.apps[found[1]]['data'][found[2]]
        return ''

    def accessibility_report(self, _):
        enabled = [name.split('/') for name in self.settings['enabled_accessibility_services'].split(':') if name]
        # Android는 클래스 이름이 패키지 이름으로 시작하면 그 부분을 줄여 적는다.
        bound = ', '.join(f'Service[id={package}/{name.removeprefix(package)}, isDefault=false]'
                          for package, name in enabled)
        return f'Bound services:{{{bound}}}\nEnabled services:{{}}'

    def installed_copy(self, name):
        self.apps[f'{APP}.{name}'] = {'apk_sha256': 'earlier-build', 'data': dict(self.apps[APP]['data']),
                                      'debuggable': True}

    def installs(self):
        return [call for call in self.calls if call[0] == 'install']


class PhoneCase(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name) / 'run'
        self.apks = Path(folder.name)

    def apk(self, phone, file_name, package):
        apk = self.apks / file_name
        apk.write_bytes(file_name.encode())
        phone.apk_packages[apk] = package
        return apk

    @contextlib.contextmanager
    def connected(self, phone):
        with mock.patch.object(copies, 'adb', phone.adb), \
                mock.patch.object(copies, 'connect', lambda config: None), \
                mock.patch.object(copies, 'read_apk_package', lambda state, apk: phone.apk_packages[apk]), \
                mock.patch.object(copies.time, 'sleep', lambda seconds: None), \
                mock.patch('builtins.print'):
            yield

    def begin(self):
        copies.begin_test(self.folder, CONFIG)
        return copies.load_state(self.folder)


class CopiesTest(PhoneCase):
    def test_an_apk_of_the_user_app_itself_is_refused_before_anything_is_installed(self):
        phone = FakePhone()
        apk = self.apk(phone, 'user.apk', APP)

        with self.connected(phone):
            state = self.begin()
            with self.assertRaises(SystemExit) as stopped:
                copies.install_copy(state, 'fix1', apk, [])

        self.assertIn('applicationId com.example.app.fix1', str(stopped.exception))
        self.assertEqual(phone.installs(), [])
        self.assertEqual(phone.apps[APP]['apk_sha256'], 'user-build')

    def test_copies_get_the_user_data_and_take_turns_then_the_user_app_comes_back(self):
        phone = FakePhone()
        first, second = self.apk(phone, 'fix1.apk', APP + '.fix1'), self.apk(phone, 'fix2.apk', APP + '.fix2')
        before = dict(phone.settings)

        with self.connected(phone):
            state = self.begin()
            copies.install_copy(state, 'fix1', first, [])
            copies.install_copy(state, 'fix2', second, [])
            copies.use_app(state, 'fix1')
            during_first = phone.settings['enabled_accessibility_services']
            copies.use_app(state, 'fix2')
            during_second = phone.settings['enabled_accessibility_services']
            copied_data = phone.apps[APP + '.fix1']['data']
            copies.use_app(state, 'app')
            copies.remove_copies(state, [])
            copies.end_test(self.folder, state)

        self.assertEqual(during_first, f'{OTHER_SERVICE}:{service("fix1")}')
        self.assertEqual(during_second, f'{OTHER_SERVICE}:{service("fix2")}')
        self.assertEqual(copied_data, phone.apps[APP]['data'])
        self.assertEqual(phone.settings, before)
        self.assertFalse((self.folder / 'device-backup').exists())
        self.assertTrue(json.loads((self.folder / 'phone.json').read_text())['ended'])
        self.assertEqual(set(phone.apps), {APP})

    def test_installing_the_same_build_again_copies_the_current_user_data(self):
        phone = FakePhone()
        apk = self.apk(phone, 'fix1.apk', APP + '.fix1')

        with self.connected(phone):
            state = self.begin()
            copies.install_copy(state, 'fix1', apk, [])
            phone.apps[APP]['data'][DATA] = b'<map>edited keywords</map>'
            copies.install_copy(state, 'fix1', apk, [])

        self.assertEqual(len(phone.installs()), 1)
        self.assertEqual(phone.apps[APP + '.fix1']['data'][DATA], b'<map>edited keywords</map>')

    def test_a_name_already_used_by_another_build_is_refused(self):
        phone = FakePhone()
        phone.installed_copy('fix1')
        apk = self.apk(phone, 'fix1.apk', APP + '.fix1')

        with self.connected(phone):
            state = self.begin()
            with self.assertRaises(SystemExit) as stopped:
                copies.install_copy(state, 'fix1', apk, [])

        self.assertIn('another build', str(stopped.exception))
        self.assertEqual(phone.installs(), [])

    def test_remove_keeps_the_named_copies_and_the_user_app(self):
        phone = FakePhone()
        for name in ('fix1', 'fix2', 'fix3'):
            phone.installed_copy(name)

        with self.connected(phone):
            state = self.begin()
            copies.remove_copies(state, ['fix2', 'fix3'])

        self.assertEqual(set(phone.apps), {APP, APP + '.fix2', APP + '.fix3'})

    def test_remove_keeps_every_copy_named_by_a_repeated_keep(self):
        phone = FakePhone()
        for name in ('fix1', 'fix2', 'fix3', 'fix4'):
            phone.installed_copy(name)

        with self.connected(phone), contextlib.redirect_stdout(io.StringIO()):
            self.begin()
            argv = ['copies.py', '--folder', str(self.folder), 'remove', '--keep', 'fix1', '--keep', 'fix2', 'fix3']
            with mock.patch('sys.argv', argv):
                copies.main()

        self.assertEqual(set(phone.apps), {APP, APP + '.fix1', APP + '.fix2', APP + '.fix3'})

    def test_remove_given_copy_names_stops_before_removing_and_says_to_use_keep_or_no_arguments(self):
        phone = FakePhone()
        phone.installed_copy('fix1')
        phone.installed_copy('fix2')

        with self.connected(phone), contextlib.redirect_stderr(io.StringIO()):
            self.begin()
            argv = ['copies.py', '--folder', str(self.folder), 'remove', 'fix1']
            with mock.patch('sys.argv', argv), self.assertRaises(SystemExit) as stopped:
                copies.main()

        self.assertIn('--keep', str(stopped.exception))
        self.assertIn('no arguments', str(stopped.exception))
        self.assertEqual(set(phone.apps), {APP, APP + '.fix1', APP + '.fix2'})

    def test_a_copy_the_user_turned_on_before_the_test_is_kept(self):
        phone = FakePhone()
        phone.installed_copy('fix1')
        phone.installed_copy('fix2')
        phone.settings['enabled_accessibility_services'] = f'{OTHER_SERVICE}:{service("fix1")}'

        with self.connected(phone):
            state = self.begin()
            with self.assertRaises(SystemExit) as stopped:
                copies.remove_copies(state, [])

        self.assertIn(APP + '.fix1', str(stopped.exception))
        self.assertEqual(set(phone.apps), {APP, APP + '.fix1', APP + '.fix2'})

    def test_end_refuses_while_a_copy_installed_in_this_test_is_on_the_phone(self):
        phone = FakePhone()
        phone.installed_copy('old')
        apk = self.apk(phone, 'fix1.apk', APP + '.fix1')

        with self.connected(phone):
            state = self.begin()
            copies.install_copy(state, 'fix1', apk, [])
            phone.settings['enabled_accessibility_services'] = service('fix1')
            with self.assertRaises(SystemExit) as stopped:
                copies.end_test(self.folder, state)

        self.assertIn(APP + '.fix1', str(stopped.exception))
        self.assertNotIn(APP + '.old', str(stopped.exception))
        self.assertIn('remove', str(stopped.exception))
        self.assertEqual(phone.settings['enabled_accessibility_services'], service('fix1'))
        self.assertTrue((self.folder / 'device-backup').exists())
        self.assertFalse(json.loads((self.folder / 'phone.json').read_text())['ended'])
        self.assertEqual(set(phone.apps), {APP, APP + '.old', APP + '.fix1'})

    def test_end_after_remove_succeeds_and_a_kept_copy_does_not_block(self):
        phone = FakePhone()
        phone.installed_copy('old')
        first, second = self.apk(phone, 'fix1.apk', APP + '.fix1'), self.apk(phone, 'fix2.apk', APP + '.fix2')

        with self.connected(phone):
            state = self.begin()
            copies.install_copy(state, 'fix1', first, [])
            copies.install_copy(state, 'fix2', second, [])
            copies.remove_copies(state, ['old', 'fix2'])
            copies.end_test(self.folder, state)

        self.assertEqual(set(phone.apps), {APP, APP + '.old', APP + '.fix2'})
        self.assertTrue(json.loads((self.folder / 'phone.json').read_text())['ended'])

    def test_end_keeps_the_backup_when_the_user_data_changed(self):
        phone = FakePhone()

        with self.connected(phone):
            state = self.begin()
            phone.apps[APP]['data'][DATA] = b'<map>changed</map>'
            with self.assertRaises(SystemExit) as stopped:
                copies.end_test(self.folder, state)

        self.assertIn('app_data_sha256', str(stopped.exception))
        self.assertEqual((self.folder / 'device-backup' / 'settings.xml').read_bytes(), b'<map>user keywords</map>')
        self.assertFalse(json.loads((self.folder / 'phone.json').read_text())['ended'])

    def test_a_second_begin_before_end_is_refused(self):
        phone = FakePhone()

        with self.connected(phone):
            self.begin()
            phone.settings['enabled_accessibility_services'] = service('fix1')
            with self.assertRaises(SystemExit) as stopped:
                self.begin()

        self.assertIn('run end first', str(stopped.exception))
        before = json.loads((self.folder / 'phone.json').read_text())['before']
        self.assertEqual(before['enabled_accessibility_services'], f'{OTHER_SERVICE}:{USER_SERVICE}')


class PlayBuildTest(PhoneCase):
    """쓰는 앱이 debuggable이 아니면 run-as를 쓰지 않고 버전과 설치 시각으로 전후를 견준다."""

    def test_begin_keeps_no_backup_and_records_version_and_install_times(self):
        phone = FakePhone()
        phone.play_build()

        with self.connected(phone):
            state = self.begin()

        before = state['before']
        self.assertFalse(state['debuggable'])
        self.assertIn('versionName=0.5.0', before['app_version_and_install_times'])
        self.assertIn('lastUpdateTime=2026-12-07 17:45:14', before['app_version_and_install_times'])
        self.assertNotIn('app_data_sha256', before)
        self.assertEqual(list((self.folder / 'device-backup').iterdir()), [])

    def test_a_copy_keeps_its_own_settings_unless_a_settings_file_is_given(self):
        phone = FakePhone()
        phone.play_build()
        apk = self.apk(phone, 'fix1.apk', APP + '.fix1')
        given = self.apks / 'settings.xml'
        given.write_bytes(b'<map>given</map>')

        with self.connected(phone), mock.patch('builtins.print') as printed:
            state = self.begin()
            copies.install_copy(state, 'fix1', apk, [])
            self.assertEqual(phone.apps[APP + '.fix1']['data'], {})
            copies.install_copy(state, 'fix1', apk, [given])

        self.assertIn('not copied', str(printed.call_args_list))
        self.assertEqual(phone.apps[APP + '.fix1']['data'][DATA], b'<map>given</map>')
        self.assertEqual(phone.apps[APP]['data'][DATA], b'<map>user keywords</map>')

    def test_a_settings_file_with_another_name_is_refused(self):
        phone = FakePhone()
        phone.play_build()
        apk = self.apk(phone, 'fix1.apk', APP + '.fix1')
        other = self.apks / 'other.xml'
        other.write_bytes(b'x')

        with self.connected(phone):
            state = self.begin()
            with self.assertRaises(SystemExit) as stopped:
                copies.install_copy(state, 'fix1', apk, [other])

        self.assertIn('settings.xml', str(stopped.exception))
        self.assertEqual(phone.installs(), [])

    def test_end_restores_accessibility_and_verifies_by_version_and_install_times(self):
        phone = FakePhone()
        phone.play_build()
        apk = self.apk(phone, 'fix1.apk', APP + '.fix1')
        before = dict(phone.settings)

        with self.connected(phone), mock.patch('builtins.print') as printed:
            state = self.begin()
            copies.install_copy(state, 'fix1', apk, [])
            copies.use_app(state, 'fix1')
            copies.use_app(state, 'app')
            copies.remove_copies(state, [])
            copies.end_test(self.folder, state)

        self.assertEqual(phone.settings, before)
        self.assertIn('restored and verified', str(printed.call_args_list))
        self.assertNotIn('app_data_sha256', str(printed.call_args_list))
        self.assertTrue(json.loads((self.folder / 'phone.json').read_text())['ended'])

    def test_end_refuses_when_the_user_app_was_updated_during_the_test(self):
        phone = FakePhone()
        phone.play_build()

        with self.connected(phone):
            state = self.begin()
            phone.version = 'versionCode=9\nversionName=0.5.1'
            with self.assertRaises(SystemExit) as stopped:
                copies.end_test(self.folder, state)

        self.assertIn('app_version_and_install_times', str(stopped.exception))
        self.assertFalse(json.loads((self.folder / 'phone.json').read_text())['ended'])


if __name__ == '__main__':
    unittest.main()
