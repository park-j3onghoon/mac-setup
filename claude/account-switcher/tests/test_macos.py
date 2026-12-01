import subprocess
import sys
import unittest
from unittest.mock import Mock, patch

from macos import (ITEM_NOT_FOUND, Keychain, KeychainDenied, KeychainError, NativeKeychain,
                   SavedCredentialDenied, SavedCredentialError, Vault, process_arguments, process_environment,
                   system_awake)


class ProcessArgumentsTests(unittest.TestCase):
    def test_arguments_with_spaces_come_back_word_for_word(self):
        """ps는 인자를 공백으로 이어 붙이므로, 공백이 든 훅 설정 JSON과 한글 인자도 다른 프로세스의 argv 그대로 읽는다."""
        argv = ['/bin/bash', '-c', 'read line', 'bash', '--settings',
                '{"hooks": {"Stop": [{"command": "\\"${HOOK_BIN:-hook}\\" stop"}]}}', '한글 인자']
        child = subprocess.Popen(argv, stdin=subprocess.PIPE)
        self.addCleanup(child.wait)
        self.addCleanup(child.stdin.close)

        arguments = process_arguments(child.pid)

        self.assertEqual(arguments, argv)


class ProcessEnvironmentTests(unittest.TestCase):
    def test_arguments_and_values_with_an_equals_sign_stay_out_of_the_variables(self):
        """ps -E는 인자와 환경을 공백으로 이어 붙여, 첫 프롬프트의 「ANTHROPIC_BASE_URL=…」나 NODE_OPTIONS 값의 공백 뒤 단어를 환경 변수로 읽었다. 다른 프로세스의 환경을 변수 단위로 읽는다."""
        argv = [sys.executable, '-c', 'import sys; sys.stdin.read()', 'ANTHROPIC_BASE_URL=http://localhost:4000 로 테스트해줘']
        environment = {'CMUX_SURFACE_ID': 'pane-1', 'NODE_OPTIONS': '--max-old-space-size=4096 --trace-warnings'}
        child = subprocess.Popen(argv, stdin=subprocess.PIPE, env=environment)
        self.addCleanup(child.wait)
        self.addCleanup(child.stdin.close)

        variables = process_environment(child.pid)

        self.assertEqual({key: variables.get(key) for key in (*environment, 'ANTHROPIC_BASE_URL', '--max-old-space-size')},
                         dict(environment, ANTHROPIC_BASE_URL=None, **{'--max-old-space-size': None}))


class FakeSecurity:
    """/usr/bin/security over a dict of (service, account) items, recording each call."""

    def __init__(self):
        self.items, self.calls = {}, []

    def __call__(self, command, **kwargs):
        self.calls.append((command, kwargs))
        if command[1] == '-i':
            words = kwargs['input'].decode().split('"')
            self.items[(words[3], words[1])] = bytes.fromhex(words[5])
            return Mock(returncode=0)
        key = (command[command.index('-s') + 1], command[command.index('-a') + 1])
        if key not in self.items:
            return Mock(returncode=ITEM_NOT_FOUND)
        if command[1] == 'delete-generic-password':
            del self.items[key]
            return Mock(returncode=0)
        return Mock(returncode=0, stdout=self.items[key])


class ChildProcessTests(unittest.TestCase):
    def test_security_and_pmset_are_spawned_without_forking_the_service(self):
        """security와 pmset은 close_fds=False로 실행한다. 3.14 subprocess는 macOS에서 그래야 서비스를 fork하지 않고
        posix_spawn하며, Python이 연 fd는 PEP 446에 따라 상속되지 않는다."""
        security = FakeSecurity()
        native = NativeKeychain(Mock(allow_interaction=False, **{'locked.return_value': False}), 'fixture', security)
        pmset = Mock(return_value=Mock(returncode=0, stdout='Current System Capabilities are: CPU Graphics'))

        native.write_item({'claudeAiOauth': {'accessToken': 'fixture-token'}})
        native.delete()
        system_awake(pmset)

        self.assertEqual([kwargs.get('close_fds') for _, kwargs in security.calls], [False, False, False])
        self.assertIs(pmset.call_args.kwargs['close_fds'], False)


class SavedLoginAccessTests(unittest.TestCase):
    def test_access_list_refusal_is_told_apart_from_a_locked_keychain(self):
        """승인창 없이 거부된 상태 코드는 키체인이 열려 있을 때만 접근 거부로 보고, 잠긴 키체인이면 잠시 못 읽는 것으로 본다."""
        keychain = Keychain.__new__(Keychain)
        for locked, kind in ((False, KeychainDenied), (True, KeychainError)):
            with self.subTest(locked=locked):
                keychain.locked = lambda: locked

                error = keychain.failure('read', -25293)

                self.assertIs(type(error), kind)

    def test_denied_saved_login_names_the_command_that_restores_access(self):
        """Python이 바뀌어 보관본을 거부당하면 재승인이 필요한 상태로 따로 알리고 할 일을 적는다."""
        keychain = Mock(allow_interaction=False)
        keychain.read.side_effect = KeychainDenied('Keychain read denied or unavailable: status=-25293')

        with self.assertRaises(SavedCredentialDenied) as raised:
            Vault(keychain, 'fixture').read('__transaction__')

        self.assertIn('migrate-vault-security', str(raised.exception))
        self.assertIsInstance(raised.exception, SavedCredentialError)

    def test_security_store_keeps_saved_logins_in_items_security_owns(self):
        """옮긴 보관본은 /usr/bin/security로 쓰고 읽고 지우며, 없는 항목은 오류가 아니라 없음이다."""
        value = {'oauth': {'accessToken': 'fixture-token'}, 'account': {'emailAddress': 'a@example.com'}}
        security = FakeSecurity()
        vault = Vault(Mock(allow_interaction=False, **{'locked.return_value': False}), 'fixture',
                      security_store=True)

        with patch('macos.subprocess.run', side_effect=security):
            vault.write('a@example.com', value)
            read, missing = vault.read('a@example.com'), vault.read('__transaction__')
            vault.delete('a@example.com')
            vault.delete('__transaction__')

        self.assertEqual((read, missing), (value, None))
        self.assertEqual(security.calls[0][0], ['/usr/bin/security', '-i'])
        self.assertIn(f'-s "{Vault.SECURITY_SERVICE}"', security.calls[0][1]['input'].decode())
        self.assertEqual(security.items, {})


if __name__ == '__main__':
    unittest.main()
