from pathlib import Path
import re
import unittest

from switchcore.version import SWITCHER_VERSION


class VersionTests(unittest.TestCase):
    def test_version_is_semantic_and_is_the_latest_changelog_entry(self):
        """버전을 올리면서 CHANGELOG 항목을 빠뜨리면 실패한다."""
        changelog = Path(__file__).resolve().parents[1] / 'CHANGELOG.md'

        latest = re.search(r'^### (\S+)', changelog.read_text(), re.MULTILINE)

        self.assertRegex(SWITCHER_VERSION, r'^\d+\.\d+\.\d+$')
        self.assertEqual(latest.group(1), SWITCHER_VERSION)
