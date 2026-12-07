import json
from pathlib import Path
import tempfile
import unittest

import install


class HeadlessPreferencesTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.profile = Path(directory.name)
        self.preferences = self.profile / 'Default' / 'Preferences'

    def test_turns_off_saved_passwords_and_autofill_and_keeps_other_preferences(self):
        self.preferences.parent.mkdir()
        self.preferences.write_text(json.dumps({
            'profile': {'name': 'AI', 'password_manager_enabled': True},
            'autofill': {'profile_enabled': True},
            'browser': {'has_seen_welcome_page': True},
        }))

        install.disable_saved_credentials(self.profile)

        self.assertEqual(json.loads(self.preferences.read_text()), {
            'profile': {'name': 'AI', 'password_manager_enabled': False, 'password_manager_leak_detection': False},
            'autofill': {'profile_enabled': False, 'credit_card_enabled': False},
            'browser': {'has_seen_welcome_page': True},
            'credentials_enable_service': False,
        })

    def test_writes_the_settings_into_a_new_profile(self):
        install.disable_saved_credentials(self.profile)

        self.assertEqual(json.loads(self.preferences.read_text()), json.loads(install.PREFERENCES.read_text()))


if __name__ == '__main__':
    unittest.main()
