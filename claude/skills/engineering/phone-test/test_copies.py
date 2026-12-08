import contextlib
import hashlib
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
        self.apps = {APP: {'apk_sha256': 'user-build', 'data': {DATA: b'<map>user keywords</map>'}}}
        self.settings = {'enabled_accessibility_services': f'{OTHER_SERVICE}:{USER_SERVICE}',
                         'accessibility_enabled': '1'}
        self.apk_packages = {}
        self.calls = []
        self.answers = [
            (r'settings get secure (\w+)$', lambda found: self.settings[found[1]]),
            (r'settings put secure (\w+) (.+)$', self.put_setting),
            (r"dumpsys package (\S+) \| grep -E 'firstInstallTime\|lastUpdateTime'$",
             lambda found: 'firstInstallTime=2026-12-07 17:19:48\nlastUpdateTime=2026-12-07 17:45:14'),
            (r'dumpsys package (\S+) \| grep -m1 versionName$', lambda found: 'versionName=0.1.2'),
            (r'pm list packages --user 0$', lambda _: '\n'.join('package:' + name for name in self.apps)),
            (r'pm path (\S+)$', lambda found: f'package:/data/app/{found[1]}/base.apk'),
            (r'sha256sum /data/app/([^/]+)/base\.apk$',
             lambda found: self.apps[found[1]]['apk_sha256'] + '  base.apk'),
            (r'run-as (\S+) sha256sum (\S+)$',
             lambda found: hashlib.sha256(self.apps[found[1]]['data'][found[2]]).hexdigest() + '  ' + found[2]),
            (r'run-as (\S+) cat (\S+)$', lambda found: self.apps[found[1]]['data'][found[2]]),
            (r'run-as (\S+) mkdir -p (\S+)$', lambda _: ''),
            (r'run-as (\S+) cat (\S+) \| run-as (\S+) sh -c (.+)$', self.copy_data),
            (r'am force-stop (\S+)$', lambda _: ''),
            (r'dumpsys accessibility$', self.accessibility_report),
        ]

    def adb(self, *arguments, timeout=30, check=True):
        self.calls.append(arguments)
        if arguments[0] == 'install':
            apk = Path(arguments[1])
            self.apps[self.apk_packages[apk]] = {'apk_sha256': hashlib.sha256(apk.read_bytes()).hexdigest(), 'data': {}}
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
        self.apps[f'{APP}.{name}'] = {'apk_sha256': 'earlier-build', 'data': dict(self.apps[APP]['data'])}

    def installs(self):
        return [call for call in self.calls if call[0] == 'install']


class CopiesTest(unittest.TestCase):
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

    def test_an_apk_of_the_user_app_itself_is_refused_before_anything_is_installed(self):
        phone = FakePhone()
        apk = self.apk(phone, 'user.apk', APP)

        with self.connected(phone):
            state = self.begin()
            with self.assertRaises(SystemExit) as stopped:
                copies.install_copy(state, 'fix1', apk)

        self.assertIn('applicationId com.example.app.fix1', str(stopped.exception))
        self.assertEqual(phone.installs(), [])
        self.assertEqual(phone.apps[APP]['apk_sha256'], 'user-build')

    def test_copies_get_the_user_data_and_take_turns_then_the_user_app_comes_back(self):
        phone = FakePhone()
        first, second = self.apk(phone, 'fix1.apk', APP + '.fix1'), self.apk(phone, 'fix2.apk', APP + '.fix2')
        before = dict(phone.settings)

        with self.connected(phone):
            state = self.begin()
            copies.install_copy(state, 'fix1', first)
            copies.install_copy(state, 'fix2', second)
            copies.use_app(state, 'fix1')
            during_first = phone.settings['enabled_accessibility_services']
            copies.use_app(state, 'fix2')
            during_second = phone.settings['enabled_accessibility_services']
            copies.end_test(self.folder, state)

        self.assertEqual(during_first, f'{OTHER_SERVICE}:{service("fix1")}')
        self.assertEqual(during_second, f'{OTHER_SERVICE}:{service("fix2")}')
        self.assertEqual(phone.apps[APP + '.fix1']['data'], phone.apps[APP]['data'])
        self.assertEqual(phone.settings, before)
        self.assertFalse((self.folder / 'device-backup').exists())
        self.assertTrue(json.loads((self.folder / 'phone.json').read_text())['ended'])
        self.assertEqual(set(phone.apps), {APP, APP + '.fix1', APP + '.fix2'})

    def test_installing_the_same_build_again_copies_the_current_user_data(self):
        phone = FakePhone()
        apk = self.apk(phone, 'fix1.apk', APP + '.fix1')

        with self.connected(phone):
            state = self.begin()
            copies.install_copy(state, 'fix1', apk)
            phone.apps[APP]['data'][DATA] = b'<map>edited keywords</map>'
            copies.install_copy(state, 'fix1', apk)

        self.assertEqual(len(phone.installs()), 1)
        self.assertEqual(phone.apps[APP + '.fix1']['data'][DATA], b'<map>edited keywords</map>')

    def test_a_name_already_used_by_another_build_is_refused(self):
        phone = FakePhone()
        phone.installed_copy('fix1')
        apk = self.apk(phone, 'fix1.apk', APP + '.fix1')

        with self.connected(phone):
            state = self.begin()
            with self.assertRaises(SystemExit) as stopped:
                copies.install_copy(state, 'fix1', apk)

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


if __name__ == '__main__':
    unittest.main()
