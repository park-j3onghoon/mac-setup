from pathlib import Path
from subprocess import CompletedProcess
import unittest
from unittest.mock import Mock, patch

import quota_dialogs as dialogs


PROMPT = """
  Usage limit reached
  Request a limit increase from your owner to continue using codex. Request
  increase?

  1. Yes (y)
› 2. No (default) (n)

  enter select · esc back
"""


class QuotaDialogTest(unittest.TestCase):
    def setUp(self):
        self.terminal = Mock()
        self.terminal.read_screen.return_value = PROMPT
        self.state = {'active': 'personal', 'desired': 'personal', 'status': 'ready',
                      'last_switch_at': 100, 'accounts': {'personal': {'account_id': 'new'}}}
        self.state_patch = patch.object(dialogs, 'load', return_value=self.state)
        self.state_patch.start()
        self.addCleanup(self.state_patch.stop)

    def test_recognizes_wrapped_workspace_credit_dialog_without_matching_its_scrollback(self):
        prompt = PROMPT.replace("Usage limit reached", "You've reached your workspace\ncredit limit").replace(
            "Request a limit increase from your owner to continue using codex. Request\n  increase?",
            "Your workspace is out of credits. Ask your workspace owner to add more. Notify owner?")
        self.assertTrue(dialogs.quota_dialog(prompt))
        self.assertFalse(dialogs.quota_dialog(prompt + '\n› New message'))

    def test_only_the_foreground_automatic_session_owns_the_dialog_when_its_proxy_metadata_is_missing(self):
        self.terminal.surfaces.return_value = {f'ttys{i}': f'PANE-{i}' for i in range(5)}
        prefix = '/tools/bin/codex --remote unix:///tmp/codex-idle-old/tui.sock -C /tmp'
        binding = ' -c shell_environment_policy.set.CMUX_CODEX_PID="10" -c shell_environment_policy.set.CMUX_SURFACE_ID="PANE-0"'
        rows = f"""10 ttys0 S+ {prefix}{binding}
11 ttys1 S+ /tools/bin/codex
12 ttys2 S+ /tools/bin/codex --remote unix:///another/server -C /tmp
13 ttys3 S {prefix}{binding}
14 ttys4 S+ {prefix}{binding}
"""
        with patch.object(dialogs.subprocess, 'run', side_effect=[
                CompletedProcess([], 0, '10\n11\n12\n13\n14'), CompletedProcess([], 0, rows)]), \
             patch.object(Path, 'is_socket', return_value=True):
            self.assertEqual(dialogs.managed_surfaces(self.terminal), ['PANE-0'])

    def test_rejects_a_capacity_reading_from_a_different_workspace(self):
        client = Mock()
        client.request.return_value = {'accountId': 'other', 'rateLimits': {'primary': {'usedPercent': 3}}}
        with patch.object(dialogs, 'Rpc', return_value=client):
            self.assertFalse(dialogs.has_capacity('new'))

    def test_recovers_each_matching_managed_terminal_after_verifying_the_switched_account(self):
        self.terminal.read_screen.side_effect = [PROMPT, PROMPT, PROMPT, PROMPT, PROMPT + 'Other input']
        with patch.object(dialogs, 'managed_surfaces', return_value=['a', 'b', 'c']), \
             patch.object(dialogs, 'has_capacity', return_value=True):
            count = dialogs.recover(self.terminal)

        self.assertEqual(count, 2)
        self.assertEqual([call.args for call in self.terminal.dismiss.call_args_list], [('a',), ('b',)])

    def test_keeps_the_prompt_when_the_new_account_has_no_verified_capacity(self):
        with patch.object(dialogs, 'managed_surfaces', return_value=['a']), \
             patch.object(dialogs, 'has_capacity', return_value=False):
            count = dialogs.recover(self.terminal)

        self.assertEqual(count, 0)
        self.terminal.dismiss.assert_not_called()

    def test_keeps_a_different_view_opened_after_the_first_screen_read(self):
        self.terminal.read_screen.side_effect = [PROMPT, PROMPT + 'Approval required']
        with patch.object(dialogs, 'managed_surfaces', return_value=['a']), \
             patch.object(dialogs, 'has_capacity', return_value=True):
            count = dialogs.recover(self.terminal)

        self.assertEqual(count, 0)
        self.terminal.dismiss.assert_not_called()
