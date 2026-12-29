import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from switchcore import subscriptions


class SubscriptionTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / 'ai-subscriptions.json'
        setting = patch.object(subscriptions, 'SETTINGS_FILE', self.path)
        setting.start()
        self.addCleanup(setting.stop)

    def test_subscription_changes_apply_without_reloading_modules(self):
        config = {'primary': 'alice', 'fallback': 'bob', 'personal2': 'carol'}
        self.assertEqual(len(subscriptions.subscribed()), 5)
        self.path.write_text(json.dumps({'subscribed': ['codex.company', 'claude.company']}))
        self.assertEqual(subscriptions.subscribed(), {'codex.company', 'claude.company'})
        self.assertEqual(subscriptions.claude_accounts(config), {'bob': 'claude.company'})

        self.path.write_text(json.dumps({'subscribed': ['claude.personal', 'codex.personal']}))
        self.assertEqual(subscriptions.claude_accounts(config), {'alice': 'claude.personal'})
        self.assertEqual(subscriptions.subscribed(), {'codex.personal', 'claude.personal'})

        self.path.write_text(json.dumps({'subscribed': ['claude.company', 'claude.personal2']}))
        self.assertEqual(subscriptions.claude_accounts(config), {'bob': 'claude.company', 'carol': 'claude.personal2'})

    def test_bad_or_empty_settings_never_enable_extra_accounts(self):
        for data in ('', '{}', '[]', '{"subscribed": []}', '{"subscribed": ["codex"]}',
                     '{"subscribed": "codex.company"}', '{"subscribed": [null]}'):
            with self.subTest(data=data):
                self.path.write_text(data)
                self.assertFalse(subscriptions.subscribed())

    def test_auto_uses_only_confirmed_high_tiers_and_tracks_downgrades(self):
        self.path.write_text(json.dumps({'subscribed': [name + ':auto' for name in subscriptions.ACCOUNTS]}))
        self.assertFalse(subscriptions.subscribed())
        for name, plan in [('codex.personal', 'free'), ('claude.company', 'default_claude_max_20x'),
                           ('codex.company', 'self_serve_business_prolite'), ('claude.personal', 'pro')]:
            subscriptions.record_plan(name, plan)
        self.assertEqual(subscriptions.subscribed(), {'codex.company', 'claude.company'})

        subscriptions.record_plan('codex.personal', 'pro')
        subscriptions.record_plan('claude.personal', 'default_claude_max_5x')
        subscriptions.record_plan('codex.company', 'team')
        subscriptions.record_plan('claude.company', None)
        self.assertEqual(subscriptions.subscribed(), {'codex.personal', 'claude.personal'})

    def test_manual_selection_and_removal_take_precedence_over_plan(self):
        self.path.write_text(json.dumps({'subscribed': ['codex.company', 'claude.personal:auto']}))
        subscriptions.record_plan('codex.personal', 'pro')
        subscriptions.record_plan('claude.personal', 'unknown')
        self.assertEqual(subscriptions.subscribed(), {'codex.company'})

    def test_codex_pro_tiers_enable_only_a_listed_profile(self):
        self.path.write_text(json.dumps({'subscribed': ['codex.personal:auto']}))
        for plan in ('prolite', 'pro', 'promax'):
            with self.subTest(plan=plan):
                subscriptions.record_plan('codex.personal', plan)
                self.assertEqual(subscriptions.subscribed(), {'codex.personal'})
