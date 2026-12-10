from pathlib import Path
import re
import unittest

from switchcore.version import SWITCHER_VERSION


class VersionTests(unittest.TestCase):
    def test_version_is_semantic_and_is_the_latest_changelog_entry(self):
        """올린 버전에 CHANGELOG 항목이 없거나 x.y.z가 아니면 실패한다. 태그 이름 account-switcher-v<버전>이 이 값을 쓴다."""
        changelog = Path(__file__).resolve().parents[1] / 'CHANGELOG.md'

        latest = re.search(r'^### (\S+)', changelog.read_text(), re.MULTILINE)

        self.assertRegex(SWITCHER_VERSION, r'^\d+\.\d+\.\d+$')
        self.assertEqual(latest.group(1), SWITCHER_VERSION)
