import plistlib
import subprocess
import unittest
from unittest import mock

import adb_wait

SERIAL = 'R3CX0000000'
ADB = '/sdk/platform-tools/adb'


def adb_interface(owner=None):
    interface = {'bInterfaceClass': 255, 'bInterfaceSubClass': 66, 'USB Serial Number': SERIAL}
    if owner:
        interface['UsbExclusiveOwner'] = owner
    return interface


class FakeUsb:
    """ioreg와 adb 명령에 답하는 가짜 USB 버스와 adb server다. server를 다시 띄우면 주인 없는 폰을 잡는다."""

    def __init__(self, interfaces, adb_states=()):
        self.interfaces = interfaces
        self.adb_states = list(adb_states)
        self.restarts = 0
        self.clock = 0.0

    def run(self, command, **options):
        if command[:2] == ['ioreg', '-r']:
            output = plistlib.dumps(self.interfaces) if self.interfaces else b''
        elif command == [ADB, 'devices']:
            output = 'List of devices attached\n' + ''.join(f'{SERIAL}\t{state}\n' for state in self.adb_states)
        elif command == [ADB, 'kill-server']:
            output = ''
        elif command == [ADB, 'start-server']:
            self.restarts += 1
            if any('UsbExclusiveOwner' not in interface for interface in self.interfaces):
                self.interfaces = [adb_interface('pid 2, adb')]
                self.adb_states = ['device']
            output = ''
        else:
            raise AssertionError(f'unexpected command: {command}')
        return subprocess.CompletedProcess(command, 0, output, '')

    def sleep(self, seconds):
        self.clock += seconds


class AdbWaitTest(unittest.TestCase):
    def wait(self, usb, timeout='60'):
        with mock.patch.object(adb_wait.subprocess, 'run', usb.run), \
                mock.patch.object(adb_wait.time, 'sleep', usb.sleep), \
                mock.patch.object(adb_wait.time, 'monotonic', lambda: usb.clock), \
                mock.patch('sys.argv', ['adb_wait.py', '--sdk', '/sdk', '--timeout', timeout]), \
                mock.patch('builtins.print') as printed:
            try:
                adb_wait.main()
                outcome = 'exit 0'
            except SystemExit as stopped:
                outcome = str(stopped.code)
        return outcome, ' '.join(str(call.args[0]) for call in printed.call_args_list)

    def test_returns_ready_without_restart_when_adb_lists_phone(self):
        usb = FakeUsb([adb_interface('pid 1, adb')], ['device'])

        outcome, printed = self.wait(usb)

        self.assertEqual(('exit 0', 'phone ready'), (outcome, printed))
        self.assertEqual(0, usb.restarts)

    def test_restarts_server_once_when_phone_on_usb_is_missed(self):
        usb = FakeUsb([adb_interface()])

        outcome, printed = self.wait(usb)

        self.assertEqual('exit 0', outcome)
        self.assertEqual(1, usb.restarts)
        self.assertIn('restarting adb server', printed)
        self.assertTrue(printed.endswith('phone ready'))
        self.assertNotIn(SERIAL, printed)

    def test_waits_without_restart_when_phone_is_not_on_usb(self):
        usb = FakeUsb([])

        outcome, printed = self.wait(usb, timeout='30')

        self.assertEqual('phone not ready: phone not on USB', outcome)
        self.assertEqual(0, usb.restarts)
        self.assertGreaterEqual(usb.clock, 30)

    def test_waits_without_restart_when_another_process_holds_phone(self):
        usb = FakeUsb([adb_interface('pid 7, adb')])

        outcome, printed = self.wait(usb, timeout='30')

        self.assertEqual('phone not ready: phone on USB held by pid 7, adb', outcome)
        self.assertEqual(0, usb.restarts)

    def test_waits_without_restart_when_adb_lists_phone_unauthorized(self):
        usb = FakeUsb([adb_interface('pid 1, adb')], ['unauthorized'])

        outcome, printed = self.wait(usb, timeout='30')

        self.assertEqual('phone not ready: adb lists the phone as unauthorized', outcome)
        self.assertEqual(0, usb.restarts)
        self.assertNotIn(SERIAL, outcome + printed)


if __name__ == '__main__':
    unittest.main()
