import contextlib
import datetime
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

os.environ['TZ'] = 'Asia/Seoul'
time.tzset()
HERE = Path(__file__).resolve().parent
SPEC = importlib.util.spec_from_file_location('night', HERE / 'night.py')
night = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(night)
PERSONAL, COMPANY = 'me@example.com', 'work@example.org'
CONFIG = {'primary': PERSONAL, 'fallback': COMPANY}


def ts(text):
    return datetime.datetime.fromisoformat(text).timestamp()


def reading(percent, resets_at, checked_at):
    return {'percent': float(percent), 'resets_at': resets_at, 'checked_at': checked_at, 'blocked': False}


def usage_entry(percent, resets_at, checked_at, **extra):
    windows = [{'name': 'seven_day', 'percent': percent, 'resets_at': resets_at, 'binding': True, 'blocked': False},
               {'name': '{"model": "x"}', 'percent': 99, 'resets_at': resets_at, 'binding': False, 'blocked': True}]
    return {'checked_at': checked_at, 'stale': None, 'windows': windows, **extra}


class Folder(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.patch(mock.patch.object(night, 'notify'))

    def patch(self, *patches):
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)

    def run_night(self, *args, now):
        with mock.patch.object(night.sys, 'argv', ['night.py', '--root', str(self.root), *args]), \
                mock.patch.object(night, 'now_ts', return_value=ts(now)), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            night.main()
        return output.getvalue()


class ControlTest(Folder):
    def test_a_spoken_budget_applies_to_one_night_and_the_next_night_uses_the_computed_value(self):
        self.run_night('budget', '30', now='2026-12-24T20:00')
        control = night.load_control(self.root)

        self.assertEqual(night.spoken_for(control, '2026-12-25'), 30)
        self.assertIsNone(night.spoken_for(control, '2026-12-26'))
        week = night.start_week(reading(23, ts('2026-12-31T03:00'), 0), 7.5, 0, True)
        self.assertEqual(night.limit_line(week, 30), 53)
        self.assertEqual(night.limit_line(week, None), 30.5)

    def test_all_means_the_ninety_percent_line_and_auto_returns_to_the_computed_value(self):
        self.run_night('budget', 'all', now='2026-12-25T02:00')
        week = night.start_week(reading(23, ts('2026-12-31T03:00'), 0), 7.5, 0, True)

        self.assertEqual(night.limit_line(week, night.spoken_for(night.load_control(self.root), '2026-12-25')), 90)
        self.run_night('budget', 'auto', now='2026-12-25T02:10')
        self.assertIsNone(night.load_control(self.root)['spoken'])

    def test_the_night_a_spoken_budget_attaches_to_depends_on_when_it_was_said(self):
        for said, expected in (('2026-12-24T08:50', '2026-12-25'), ('2026-12-25T00:30', '2026-12-25'),
                               ('2026-12-25T02:00', '2026-12-25')):
            self.run_night('budget', '30', now=said)
            self.assertEqual(night.load_control(self.root)['spoken']['night'], expected, said)

    def test_wrong_budget_inputs_are_refused(self):
        for value in ('0', '91', '삼십', '-5'):
            with self.assertRaisesRegex(SystemExit, 'budget takes'):
                self.run_night('budget', value, now='2026-12-24T20:00')
        self.assertIsNone(night.load_control(self.root)['spoken'])

    def test_on_and_off_switch_the_night_and_start_off(self):
        self.assertFalse(night.load_control(self.root)['enabled'])

        self.run_night('on', now='2026-12-24T20:00')
        self.assertTrue(night.load_control(self.root)['enabled'])
        self.run_night('off', now='2026-12-24T20:00')
        self.assertFalse(night.load_control(self.root)['enabled'])


class ReadAccountsTest(unittest.TestCase):
    def test_reads_the_seven_day_window_of_the_primary_and_fallback_accounts(self):
        now = ts('2026-12-24T18:00')
        runtime = {'active': COMPANY, 'usage': {PERSONAL: usage_entry(22.0, now + 6 * night.DAY, now - 30),
                                                COMPANY: usage_entry(32.0, now + 3 * night.DAY, now - 20)}}

        accounts = night.read_accounts(runtime, CONFIG, now)

        self.assertEqual(accounts['personal'], reading(22, now + 6 * night.DAY, now - 30))
        self.assertEqual(accounts['company']['percent'], 32.0)

    def test_values_that_cannot_be_trusted_read_as_none(self):
        now = ts('2026-12-24T18:00')
        cases = {
            'stale': usage_entry(22.0, now + night.DAY, now, stale=True),
            'reset passed': usage_entry(22.0, now, now - 60),
            'checked in the future': usage_entry(22.0, now + night.DAY, now + 61),
        }
        for name, entry in cases.items():
            self.assertIsNone(night.read_accounts({'usage': {PERSONAL: entry}}, CONFIG, now)['personal'], name)
        self.assertIsNone(night.read_accounts({'usage': {}}, CONFIG, now)['personal'])
        relogin = {'usage': {PERSONAL: usage_entry(22.0, now + night.DAY, now)},
                   'reauthentication_required': [PERSONAL]}
        self.assertIsNone(night.read_accounts(relogin, CONFIG, now)['personal'])

    def test_blocked_counts_only_binding_windows(self):
        now = ts('2026-12-24T18:00')
        entry = usage_entry(22.0, now + night.DAY, now)

        self.assertFalse(night.read_accounts({'usage': {PERSONAL: entry}}, CONFIG, now)['personal']['blocked'])
        entry['windows'][0]['blocked'] = True
        self.assertTrue(night.read_accounts({'usage': {PERSONAL: entry}}, CONFIG, now)['personal']['blocked'])


class BudgetTest(unittest.TestCase):
    thursday_reset = ts('2026-12-31T03:00')
    sunday_reset = ts('2026-12-27T20:00')

    def test_the_number_of_nights_does_not_depend_on_the_start_minute(self):
        personal = reading(60, self.thursday_reset, 0)
        company = reading(40, self.sunday_reset + 7 * night.DAY, 0)

        before = night.night_budget(ts('2026-12-30T02:59'), '2026-12-30', personal, company, 19)
        after = night.night_budget(ts('2026-12-30T03:01'), '2026-12-30', personal, company, 19)

        self.assertAlmostEqual(before, after, delta=0.05)

    def test_an_untrusted_company_value_adds_nothing(self):
        now = ts('2026-12-26T01:00')
        personal = reading(31, self.thursday_reset, now)

        without = night.night_budget(now, '2026-12-26', personal, None, 19)
        at_zero = night.night_budget(now, '2026-12-26', personal, reading(0, self.sunday_reset, now), 19)

        self.assertGreater(at_zero, without)

    def test_a_company_reset_later_than_the_personal_one_counts_only_its_share(self):
        now = ts('2026-12-28T01:00')
        personal = reading(20, self.thursday_reset, now)
        later = reading(40, ts('2027-01-03T20:00'), now)
        t = (self.thursday_reset - now) / night.DAY
        tc = (later['resets_at'] - now) / night.DAY

        budget = night.night_budget(now, '2026-12-28', personal, later, 19)

        self.assertAlmostEqual(budget, (70 + 50 * t / tc - 19 * t / 2) / 4, places=6)

    def test_the_day_share_counts_the_promotion_end_inside_the_week(self):
        now = ts('2026-12-31T03:05')
        personal = reading(1, ts('2027-01-07T03:00'), now)
        company = reading(40, ts('2027-01-03T20:00'), now)

        budget = night.night_budget(now, '2026-12-31', personal, company, 19)
        with mock.patch.object(night, 'PROMO', (night.PROMO[0], ts('2027-02-01T00:00'))):
            whole_week_promo = night.night_budget(now, '2026-12-31', personal, company, 19)

        self.assertLess(budget, whole_week_promo)

    def test_a_week_inside_the_promotion_does_not_depend_on_its_end(self):
        now = ts('2026-12-26T01:00')
        personal = reading(31, self.thursday_reset, now)
        company = reading(40, self.sunday_reset, now)

        budget = night.night_budget(now, '2026-12-26', personal, company, 19)
        with mock.patch.object(night, 'PROMO', (night.PROMO[0], ts('2026-12-31T04:00'))):
            earlier_end = night.night_budget(now, '2026-12-26', personal, company, 19)

        self.assertEqual(budget, earlier_end)


class PriceTest(unittest.TestCase):
    usage = {'input_tokens': 1000, 'cache_creation_input_tokens': 300,
             'cache_creation': {'ephemeral_1h_input_tokens': 100, 'ephemeral_5m_input_tokens': 200},
             'cache_read_input_tokens': 2000, 'output_tokens': 50}

    def test_each_model_is_priced_with_its_five_minute_and_one_hour_cache_writes(self):
        prices = {'claude-fable-5': 14000, 'claude-opus-5-5': 7200, 'claude-sonnet-5': 3600, 'claude-haiku-5': 190,
                  'claude-x': 14000}
        for model, millionths in prices.items():
            message = {'model': model, 'usage': self.usage}
            self.assertAlmostEqual(night.response_price(message), millionths / 1e6, places=12, msg=model)

    def test_the_promotion_doubles_the_price_of_one_percent_until_it_ends(self):
        self.assertEqual(night.percent_price(ts('2027-01-04T08:59')), 42)
        self.assertEqual(night.percent_price(ts('2027-01-04T09:00')), 21)
        self.assertEqual(night.percent_price(ts('2026-12-22T03:59')), 21)

    def test_usage_days_count_promotion_hours_as_half(self):
        days = night.usage_days(ts('2026-12-31T03:05'), ts('2027-01-07T03:00'))

        self.assertAlmostEqual(days, 4.873, places=3)


class WeekTest(unittest.TestCase):
    def test_a_jittered_or_old_resets_at_keeps_the_week_and_the_limit(self):
        reset = ts('2026-12-31T03:00')
        week = night.start_week(reading(60, reset, 0), 29.5, 0, True)

        self.assertFalse(night.new_week(week, reading(61, reset + 1, 0), ts('2026-12-31T02:00')))
        self.assertFalse(night.new_week(week, reading(61, reset + 1, 0), ts('2026-12-31T03:01')))
        self.assertFalse(night.new_week(week, reading(61, reset - 7 * night.DAY, 0), ts('2026-12-31T03:01')))
        self.assertTrue(night.new_week(week, reading(0, reset + 7 * night.DAY, 0), ts('2026-12-31T03:01')))

    def test_the_new_week_limit_comes_from_its_first_value_and_ignores_the_spoken_budget(self):
        now = ts('2026-12-31T03:05')
        personal = reading(1, ts('2027-01-07T03:00'), now)
        budget = night.night_budget(now, '2026-12-31', personal, reading(40, ts('2027-01-03T20:00'), now), 19)

        week = night.start_week(personal, budget, 50.0, False)

        self.assertEqual(night.limit_line(week, 30), 1 + budget)
        self.assertEqual(night.limit_line(week, 'all'), 1 + budget)


class UsageEstimateTest(unittest.TestCase):
    def test_spending_raises_the_estimate_by_the_price_of_one_percent_at_that_time(self):
        week = night.start_week(reading(20, 0, 0), 7.5, 100.0, True)
        during, after = ts('2026-12-25T02:00'), ts('2027-01-06T02:00')

        self.assertEqual(night.estimate_usage(week, 20, 100.0, during), 21)
        self.assertEqual(night.estimate_usage(week, 20, 100.0 + 2 * 42, during), 23)
        self.assertEqual(night.estimate_usage(week, 20, 100.0 + 2 * 21, after), 23)

    def test_spending_keeps_counting_from_the_start_when_the_server_lags_a_step(self):
        week = night.start_week(reading(20, 0, 0), 7.5, 0.0, True)

        self.assertEqual(night.estimate_usage(week, 21, 3 * 21, ts('2027-01-06T02:00')), 24)


class PermitTest(unittest.TestCase):
    limit = 29.5
    during, after = ts('2026-12-25T02:00'), ts('2027-01-06T02:00')

    def permit(self, percent, age_minutes=0, now=None, end_at=None):
        now = now or self.during
        personal = reading(percent, now + 3 * night.DAY, now - age_minutes * 60)
        return night.permit_expiry(now, personal, percent + 1, self.limit, end_at or now + 6 * 3600), now

    def test_permit_length_steps_down_as_the_estimate_nears_the_limit_in_and_after_the_promotion(self):
        for now, steps in ((self.during, ((24, 10), (25, 6), (27, 3), (28, None))),
                           (self.after, ((21, 10), (22, 6), (24, 3), (26, None)))):
            for percent, minutes in steps:
                expiry, _ = self.permit(percent, now=now)
                self.assertEqual(expiry and (expiry - now) / 60, minutes, (now, percent))
                usage = percent + 1
                self.assertEqual(night.wrapping_up(usage, self.limit, now), minutes in (3, None), (now, percent))
                self.assertEqual(night.over_limit(usage, self.limit, now), minutes is None, (now, percent))

    def test_a_night_rests_when_its_budget_cannot_carry_a_ten_minute_permit(self):
        self.assertTrue(night.rests(4.5, self.during))
        self.assertFalse(night.rests(4.6, self.during))
        self.assertTrue(night.rests(8.1, self.after))
        self.assertFalse(night.rests(8.2, self.after))

    def test_a_three_minute_old_value_near_the_limit_gives_no_permit(self):
        self.assertIsNone(self.permit(27, age_minutes=3)[0])
        expiry, now = self.permit(24, age_minutes=9)
        self.assertEqual(expiry - now, 60)

    def test_a_value_stamped_ahead_of_the_mac_clock_does_not_lengthen_the_permit(self):
        expiry, now = self.permit(27, age_minutes=-59 / 60)

        self.assertEqual(expiry - now, 3 * 60)

    def test_the_permit_never_passes_the_end_ten_minutes_or_the_reset(self):
        now = ts('2026-12-25T08:40')
        expiry, _ = self.permit(20, now=now, end_at=ts('2026-12-25T08:45'))
        self.assertEqual(expiry, ts('2026-12-25T08:45'))
        now = ts('2026-12-31T02:55')
        personal = reading(20, ts('2026-12-31T03:00'), now)
        self.assertEqual(night.permit_expiry(now, personal, 21, 29.5, ts('2026-12-31T08:45')), ts('2026-12-31T03:00'))
        self.assertIsNone(night.permit_expiry(ts('2026-12-31T02:59:30'), personal, 21, 29.5, ts('2026-12-31T08:45')))

    def test_no_value_age_or_estimate_lets_the_measured_peak_pass_the_limit(self):
        ascending = sorted(night.PEAK_PRICES, key=lambda peak: peak[1])
        for now in (self.during, self.after):
            for percent in range(0, 30):
                for extra in (0, 0.4, 0.9, 1.7):
                    for age in range(10):
                        usage = percent + 1 + extra
                        personal = reading(percent, now + 3 * night.DAY, now - age * 60)
                        expiry = night.permit_expiry(now, personal, usage, self.limit, now + 6 * 3600)
                        if expiry is None:
                            continue
                        span = (expiry - personal['checked_at']) / 60
                        peak = next(price for price, minutes in ascending if minutes >= span)
                        self.assertLessEqual(usage + peak / night.percent_price(now), self.limit,
                                             (now, percent, extra, age))

    def test_a_dead_watcher_after_one_permit_cannot_pass_the_limit_with_steps_every_3m10s(self):
        for now in (self.during, self.after):
            for first_step in range(0, 190, 10):
                actual = 27.8 if now == self.during else 24.8
                personal = reading(math_floor(actual), now + 3 * night.DAY, now)
                expiry = night.permit_expiry(now, personal, personal['percent'] + 1, self.limit, now + 6 * 3600)
                steps = [now + first_step + 190 * index for index in range(5)]
                used = actual + sum(1 for moment in steps if expiry and moment < expiry)
                self.assertLessEqual(used, self.limit, (now, first_step))


def math_floor(value):
    return float(int(value))


class DayShareTest(Folder):
    night = '2026-12-31'

    def response(self, folder, message_id, moment, output=1_000_000):
        path = self.root / folder / 'session.jsonl'
        path.parent.mkdir(parents=True, exist_ok=True)
        stamp = datetime.datetime.fromtimestamp(ts(moment), datetime.timezone.utc).isoformat().replace('+00:00', 'Z')
        with open(path, 'a') as stream:
            stream.write(json.dumps({'type': 'assistant', 'timestamp': stamp, 'message': {
                'model': 'claude-opus-5-5', 'id': message_id, 'usage': {'output_tokens': output}}}) + '\n')

    def test_only_daytime_responses_of_the_last_seven_days_count_from_every_folder(self):
        self.response('-Users-me-git-x', 'git', '2026-12-30T10:00')
        self.response('-Users-me-work', 'work', '2026-12-27T23:00')
        self.response('-Users-me-work', 'first-morning', '2026-12-24T08:45')
        self.response('-Users-me-work', 'night', '2026-12-30T03:00')
        self.response('-Users-me-work', 'before-window', '2026-12-24T00:59')
        self.response('-Users-me-work', 'tonight', '2026-12-31T01:00')

        with mock.patch.object(night, 'PROJECTS', self.root):
            share = night.day_share({}, self.night)

        self.assertAlmostEqual(share, 3 * 20 / 7 / night.PRICE_PER_PERCENT, places=9)

    def test_the_second_count_of_a_night_reads_no_file(self):
        self.response('-Users-me-work', 'day', '2026-12-30T10:00')
        state = {}
        with mock.patch.object(night, 'PROJECTS', self.root):
            first = night.day_share(state, self.night)
            (self.root / '-Users-me-work/session.jsonl').unlink()

            self.assertEqual(night.day_share(state, self.night), first)
        self.assertGreater(first, 0)


class SpentTest(Folder):
    def line(self, message_id, output, model='claude-opus-5-5'):
        usage = {'input_tokens': 10, 'cache_creation_input_tokens': 100, 'cache_read_input_tokens': 1000,
                 'output_tokens': output}
        return json.dumps({'type': 'assistant', 'timestamp': '2026-12-25T01:00:00Z', 'message': {
            'model': model, 'id': message_id, 'content': [{'type': 'text', 'text': 'hi'}], 'usage': usage}})

    def price(self, output, model='claude-opus-5-5'):
        return night.response_price({'model': model, 'usage': json.loads(self.line('x', output, model))['message']['usage']})

    def test_counts_each_message_once_at_its_largest_counters_and_resumes_after_the_last_full_line(self):
        path = self.root / 'session.jsonl'
        path.write_text('\n'.join([self.line('m1', 5), self.line('m1', 20), self.line('m2', 0, 'claude-x'),
                                   json.dumps({'type': 'user', 'message': {'content': 'usage'}})]) + '\n'
                        + self.line('m3', 1000)[:40])
        ledger = {}

        first = night.spent(ledger, [path, self.root / 'missing.jsonl'])

        self.assertAlmostEqual(first, self.price(20) + self.price(0, 'claude-x'), places=12)
        with open(path, 'a') as stream:
            stream.write(self.line('m3', 1000)[40:] + '\n')
        self.assertAlmostEqual(night.spent(ledger, [path]), first + self.price(1000), places=12)

    def test_a_transcript_that_became_shorter_is_read_again_from_the_start(self):
        path = self.root / 'session.jsonl'
        path.write_text(''.join(self.line(f'm{index}', 5) + '\n' for index in range(4)))
        ledger = {}
        first = night.spent(ledger, [path])

        path.write_text(self.line('m9', 7) + '\n')

        self.assertAlmostEqual(night.spent(ledger, [path]), first + self.price(7), places=12)

    def test_workflow_agent_transcripts_under_subagents_are_counted(self):
        with mock.patch.object(night, 'PROJECTS', self.root), mock.patch.object(night, 'SPOBLOCK', Path('/w/repo')):
            main, *subagents = night.transcript_files('s1')
            nested = main.parent / 's1/subagents/workflows/wf_x/agent-y.jsonl'
            nested.parent.mkdir(parents=True)
            nested.write_text(self.line('m9', 1) + '\n')

            self.assertIn(nested, night.transcript_files('s1'))


class PinTest(Folder):
    def setUp(self):
        super().setUp()
        self.switcher = Path(tempfile.mkdtemp(dir=self.root))
        (self.switcher / 'config.json').write_text(json.dumps(CONFIG))
        self.original = '{"preferred": "work@example.org", "requested_at": 5, "immediate": true}\n'
        (self.switcher / 'preference.json').write_text(self.original)
        self.patch(*(mock.patch.object(night, 'SWITCHER_STATE', self.switcher),
                      mock.patch.object(night, 'launchd_loaded', return_value=True)))
        self.state = {}

    def preference(self):
        return json.loads((self.switcher / 'preference.json').read_text())

    def test_pinning_writes_the_personal_account_and_unpinning_restores_the_original_bytes(self):
        night.pin(self.root, self.state, 1000.5)

        self.assertEqual(self.preference(), {'preferred': PERSONAL, 'requested_at': 1000.5, 'immediate': True})
        self.assertTrue(night.pin_held(self.state))
        self.assertTrue((self.root / 'pin.json').exists())
        self.assertEqual(night.unpin(self.root, self.state, []), 'restored')
        self.assertEqual((self.switcher / 'preference.json').read_text(), self.original)
        self.assertFalse((self.root / 'pin.json').exists())

    def test_a_pin_cut_off_before_the_tick_saved_its_state_still_restores_the_original(self):
        night.pin(self.root, self.state, 1000.5)
        saved = night.load_state(self.root, night.night_of(1000.5))

        night.pin(self.root, saved, 1060.5)

        self.assertEqual(night.unpin(self.root, saved, []), 'restored')
        self.assertEqual((self.switcher / 'preference.json').read_text(), self.original)

    def test_the_pin_counts_only_after_the_switcher_confirms_the_personal_account(self):
        night.pin(self.root, self.state, 1000.5)
        confirmed = {'preference_at': 1000.5, 'active': PERSONAL, 'reason': 'account_pinned'}

        self.assertTrue(night.pin_confirmed(confirmed, self.state))
        for change in ({'preference_at': 999}, {'active': COMPANY}, {'reason': 'pinned_account_unverified'}):
            self.assertFalse(night.pin_confirmed({**confirmed, **change}, self.state), change)

    def test_a_preference_changed_by_the_user_stays_and_the_pin_counts_as_released(self):
        night.pin(self.root, self.state, 1000.5)
        users = {'preferred': COMPANY, 'requested_at': 2000, 'immediate': True}
        (self.switcher / 'preference.json').write_text(json.dumps(users))

        self.assertFalse(night.pin_held(self.state))
        self.assertIn('changed', night.unpin(self.root, self.state, []))
        self.assertEqual(self.preference(), users)

    def test_live_night_sessions_keep_the_pin(self):
        night.pin(self.root, self.state, 1000.5)

        self.assertIsNone(night.unpin(self.root, self.state, ['night-coord']))
        self.assertEqual(self.preference()['preferred'], PERSONAL)

    def test_no_original_file_restores_the_automatic_rule(self):
        (self.switcher / 'preference.json').unlink()
        night.pin(self.root, self.state, 1000.5)

        night.unpin(self.root, self.state, [])

        self.assertEqual(self.preference(), {})

    def test_no_pin_without_the_launchd_job(self):
        with mock.patch.object(night, 'launchd_loaded', return_value=False), \
                self.assertRaisesRegex(RuntimeError, 'not loaded'):
            night.pin(self.root, self.state, 1000.5)

        self.assertEqual((self.switcher / 'preference.json').read_text(), self.original)

FAKE_CLAUDE = """#!{python}
import json, os, sys, time
from pathlib import Path
fake = Path(os.environ['FAKE_CLAUDE_DIR'])
args = sys.argv[1:]
with open(fake / 'calls.jsonl', 'a') as stream:
    stream.write(json.dumps(args) + '\\n')
listing = json.loads((fake / 'agents.json').read_text()) if (fake / 'agents.json').exists() else []
def hooks(short_id):
    events = (fake / 'hooks').read_text().split() if (fake / 'hooks').exists() else []
    with open(fake / 'gate.log.path') as path, open(path.read().strip(), 'a') as log:
        for event in events:
            log.write(f'{{int(time.time())}} {{event}} {{short_id}}-full ok\\n')
if args[:1] == ['agents']:
    print(json.dumps(listing))
elif args[:1] == ['stop']:
    for entry in listing:
        if entry.get('id') == args[1] and entry.get('pid') and (fake / 'kill_on_stop').exists():
            os.kill(entry['pid'], 9)
            entry.pop('pid')
    (fake / 'agents.json').write_text(json.dumps(listing))
elif '--resume' in args:
    hooks(args[args.index('--resume') + 1])
elif '--bg' in args:
    name = args[args.index('--name') + 1]
    short_id = 'a%07d' % (len(listing) + 1)
    listing.append({{'id': short_id, 'sessionId': short_id + '-full', 'name': name, 'kind': 'background',
                    'cwd': os.getcwd(), 'startedAt': int(time.time() * 1000)}})
    (fake / 'agents.json').write_text(json.dumps(listing))
    if not (fake / 'no_output').exists():
        print(f'backgrounded · {{short_id}} · {{name}}')
    hooks(short_id)
"""


class SessionsTest(Folder):
    night = '2026-12-25'

    def setUp(self):
        super().setUp()
        self.fake = self.root / 'fake'
        self.fake.mkdir()
        self.spoblock = self.root / 'spoblock'
        self.spoblock.mkdir()
        self.projects = self.root / 'projects'
        executable = self.fake / 'claude'
        executable.write_text(FAKE_CLAUDE.format(python=sys.executable))
        executable.chmod(0o755)
        (self.fake / 'gate.log.path').write_text(str(self.root / 'gate.log'))
        (self.fake / 'hooks').write_text('UserPromptSubmit PreToolUse')
        patches = [mock.patch.dict(os.environ, FAKE_CLAUDE_DIR=str(self.fake)),
                   mock.patch.object(night, 'CLAUDE', executable), mock.patch.object(night, 'SPOBLOCK', self.spoblock),
                   mock.patch.object(night, 'PROJECTS', self.projects), mock.patch.object(night, 'HOOK_WAIT_SECONDS', 0),
                   mock.patch.object(night, 'LAUNCH_TIMEOUT', 5), mock.patch.object(night, 'STOP_GRACE_SECONDS', 1),
                   mock.patch.object(night, 'send_after_turn', side_effect=lambda session, short_id, prompt:
                                     night.claude('--bg', '--resume', short_id, prompt))]
        self.patch(*patches)
        self.now = time.time()
        self.state = night.load_state(self.root, self.night)
        self.state.update(stage='working', started_at=self.now - 60)

    def calls(self):
        path = self.fake / 'calls.jsonl'
        calls = [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []
        return [call for call in calls if call[:1] != ['agents']]

    def set_agents(self, listing):
        (self.fake / 'agents.json').write_text(json.dumps(listing))

    def transcript(self, session, entries, age):
        path = night.transcript_files(session)[0]
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(''.join(json.dumps(entry) + '\n' for entry in entries))
        os.utime(path, (self.now - age, self.now - age))
        return path

    def process(self, with_child=False):
        code = ('import subprocess, time; subprocess.Popen(["sleep", "300"]); time.sleep(300)' if with_child
                else 'import time; time.sleep(300)')
        child = subprocess.Popen([sys.executable, '-c', code])
        self.addCleanup(lambda: (child.kill(), child.wait()))
        time.sleep(0.3)
        return child

    def spawn(self, card='https://trello.com/c/x'):
        return night.spawn(self.root, self.night, self.state, card, 'fix the bug', self.now)


class SpawnTest(SessionsTest):
    def setUp(self):
        super().setUp()
        night.write_permit(self.root, self.now + 300)

    def test_work_goes_only_after_both_permit_hooks_ran_on_the_check_prompt(self):
        result = self.spawn()

        launch, resume = self.calls()
        self.assertIn('spawned a0000001 night-2026-12-25-w1', result)
        self.assertEqual(launch[:3], ['--bg', '--name', 'night-2026-12-25-w1'])
        self.assertEqual(launch[-1], night.CHECK_PROMPT)
        settings = json.loads(launch[launch.index('--settings') + 1])
        self.assertEqual(set(settings['hooks']), {'UserPromptSubmit', 'PreToolUse', 'Stop', 'SubagentStop'})
        self.assertIn(str(self.root / 'permit'), settings['hooks']['Stop'][0]['hooks'][0]['command'])
        self.assertIn('Bash(claude:*)', settings['permissions']['deny'])
        self.assertIn(f'Edit(/{self.root / "permit"})', settings['permissions']['deny'])
        self.assertEqual(resume[:3], ['--bg', '--resume', 'a0000001'])
        self.assertEqual(len(resume), 4)
        self.assertIn('fix the bug', resume[3])

    def test_old_hook_lines_or_only_the_prompt_hook_do_not_pass(self):
        (self.root / 'gate.log').write_text('1 PreToolUse a0000001-full ok\n1 UserPromptSubmit a0000001-full ok\n')
        (self.fake / 'hooks').write_text('UserPromptSubmit')

        with self.assertRaisesRegex(SystemExit, 'spawn failed'):
            self.spawn()

        self.assertEqual([call[0] for call in self.calls()], ['--bg', 'stop'])
        self.assertIn('failed', self.state['sessions']['a0000001'])

    def test_a_launch_without_output_is_found_by_name(self):
        (self.fake / 'no_output').touch()

        self.assertIn('spawned a0000001', self.spawn())

    def test_a_launch_that_timed_out_after_starting_the_session_is_found_by_name(self):
        real = night.claude

        def claude(*args, **options):
            result = real(*args, **options)
            if '--name' in args:
                raise subprocess.TimeoutExpired('claude', 60)
            return result
        with mock.patch.object(night, 'claude', side_effect=claude):
            self.assertIn('spawned a0000001', self.spawn())

        self.assertIn('a0000001', self.state['sessions'])
        self.assertNotIn('launching', self.state)

    def test_spawn_refuses_without_a_permit_outside_working_or_with_three_workers(self):
        for stage in ('wrapping', 'waiting', 'ending'):
            self.state['stage'] = stage
            with self.assertRaisesRegex(SystemExit, 'not working'):
                self.spawn()
        self.state['stage'] = 'working'
        self.state['sessions'] = {f'w{n}': {'name': f'night-x-w{n}', 'role': 'worker'} for n in range(3)}
        with mock.patch.object(night, 'running_workers', return_value=['a', 'b', 'c']), \
                self.assertRaisesRegex(SystemExit, 'already'):
            self.spawn()
        night.revoke_permit(self.root)
        with self.assertRaisesRegex(SystemExit, 'no live night permit'):
            self.spawn()
        self.assertEqual(self.calls(), [])


class HookTest(Folder):
    def run_hook(self, command, payload):
        return subprocess.run(['/bin/bash', '-c', command], input=json.dumps(payload), capture_output=True, text=True,
                              timeout=10).stdout

    def test_the_hook_stops_without_a_permit_with_an_expired_one_or_one_too_far_ahead(self):
        command = night.hook_command(self.root, 'PreToolUse')
        permit = self.root / 'permit'
        now = time.time()
        cases = [('missing', None), ('expired', now - 5), ('too far', now + 700)]
        for name, until in cases:
            permit.unlink(missing_ok=True)
            if until:
                night.write_permit(self.root, until)
            output = json.loads(self.run_hook(command, {'session_id': 's-1', 'tool_name': 'Bash'}))
            self.assertFalse(output['continue'], name)
            self.assertEqual(output['hookSpecificOutput']['permissionDecision'], 'deny', name)
        night.write_permit(self.root, now + 300)
        self.assertEqual(self.run_hook(command, {'session_id': 's-1'}), '')
        logged = [line.split() for line in (self.root / 'gate.log').read_text().splitlines()]
        self.assertEqual([fields[1:] for fields in logged], [['PreToolUse', 's-1', 'stop']] * 3
                         + [['PreToolUse', 's-1', 'ok']])

    def test_the_stop_hook_output_has_no_tool_decision(self):
        output = json.loads(self.run_hook(night.hook_command(self.root, 'Stop'), {'session_id': 's-2'}))

        self.assertEqual(output, {'continue': False, 'stopReason': 'night permit is missing or expired'})

    def test_the_guard_denies_remote_agents_and_scheduling_skills_only(self):
        command = night.guard_command()
        denied = [{'tool_input': {'isolation': 'remote', 'prompt': 'x'}}, {'tool_input': {'skill': 'schedule'}},
                  {'tool_input': {'skill': 'refresh-session'}}]
        for payload in denied:
            self.assertIn('"deny"', self.run_hook(command, payload), payload)
        for payload in ({'tool_input': {'isolation': 'worktree'}}, {'tool_input': {'skill': 'phone-test'}}):
            self.assertEqual(self.run_hook(command, payload), '', payload)

    def test_a_hook_that_fails_or_times_out_blocks_the_tool_call_and_the_prompt(self):
        hooks = json.loads(night.night_settings(self.root))['hooks']

        commands = [hook for event in ('PreToolUse', 'UserPromptSubmit') for group in hooks[event] for hook in group['hooks']]
        self.assertEqual(len(commands), 3)
        self.assertEqual({hook.get('onFailure') for hook in commands}, {'block'})

    def test_night_sessions_cannot_raise_the_limit_revive_the_night_or_switch_the_permit_folder(self):
        with mock.patch.object(night, 'ROOT', self.root):
            deny = json.loads(night.night_settings(self.root))['permissions']['deny']

        for prefix in ('python3 -I -B ~/.claude/skills/night-work/night.py',
                       f'python3 -I -B {Path.home()}/.claude/skills/night-work/night.py'):
            for command in ('on', 'budget', 'rehearse-permit', '--root'):
                self.assertIn(f'Bash({prefix} {command}:*)', deny)
        for path in ('control.json', '*/state.json'):
            for tool in ('Edit', 'Write'):
                self.assertIn(f'{tool}(/{self.root / path})', deny)

    def test_rehearsal_sessions_may_name_their_folder_but_still_cannot_raise_the_limit(self):
        deny = json.loads(night.night_settings(self.root))['permissions']['deny']

        prefix = 'python3 -I -B ~/.claude/skills/night-work/night.py'
        self.assertNotIn(f'Bash({prefix} --root:*)', deny)
        for command in ('on', 'budget', 'rehearse-permit'):
            self.assertIn(f'Bash({prefix} {command}:*)', deny)

    def test_the_rehearsal_permit_refuses_the_real_folder_under_another_spelling(self):
        alias = Path(str(self.root).swapcase())
        if not alias.exists():
            self.skipTest('the volume is case-sensitive')
        arguments = mock.Mock(command='rehearse-permit', minutes=10, model=None)

        with mock.patch.object(night, 'ROOT', self.root), self.assertRaisesRegex(SystemExit, 'never to the real'):
            night.run_session_command(alias, arguments, time.time())

        self.assertFalse((self.root / 'permit').exists())


class EndTest(SessionsTest):
    def setUp(self):
        super().setUp()
        (self.fake / 'kill_on_stop').touch()
        self.unpin = mock.patch.object(night, 'unpin', return_value='restored')
        self.unpinned = self.unpin.start()
        self.addCleanup(self.unpin.stop)

    def mixed_listing(self, ours):
        self.bystander = self.process()
        bystander = self.bystander.pid
        users = [{'sessionId': 'u1-full', 'kind': 'interactive', 'status': 'busy', 'pid': bystander,
                  'name': 'git-1', 'cwd': str(self.spoblock), 'startedAt': 0},
                 {'sessionId': 'u2-full', 'kind': 'interactive', 'status': 'idle', 'pid': bystander,
                  'name': 'night-looking', 'cwd': '/tmp', 'startedAt': 0},
                 {'id': 'u3', 'sessionId': 'u3-full', 'kind': 'background', 'state': 'blocked', 'name': 'b1'},
                 {'id': 'u4', 'sessionId': 'u4-full', 'kind': 'background', 'state': 'blocked', 'name': 'b2'},
                 {'id': 'n9', 'sessionId': 'n9-full', 'kind': 'background', 'pid': bystander, 'name': 'night-x-w9'}]
        mine = [{'id': short_id, 'sessionId': f'{short_id}-full', 'kind': 'background', 'pid': process.pid,
                 'name': f'night-{self.night}-{short_id}', 'cwd': str(self.spoblock), 'startedAt': 0}
                for short_id, process in ours.items()]
        for short_id in ours:
            self.state['sessions'][short_id] = {'name': f'night-{self.night}-{short_id}', 'role': 'worker',
                                                'session': f'{short_id}-full'}
        self.set_agents(users + mine)

    def test_ending_stops_only_this_devices_sessions_then_releases_the_pin(self):
        self.mixed_listing({'c1': self.process(), 'w1': self.process()})
        night.write_permit(self.root, self.now + 300)

        result = night.end_night(self.root, self.night, self.state, 'limit', self.now)

        self.assertEqual(sorted(call[1] for call in self.calls() if call[0] == 'stop'), ['c1', 'w1'])
        self.assertIsNone(self.bystander.poll())
        self.assertFalse((self.root / 'permit').exists())
        self.assertEqual(self.state['stage'], 'ended')
        self.unpinned.assert_called_once_with(self.root, self.state, [])
        self.assertIn('ended (limit)', result)

    def test_a_failed_night_ends_in_the_failed_stage(self):
        self.mixed_listing({'c1': self.process()})
        self.state['failed'] = 'the coordinator ended twice without done'

        result = night.end_night(self.root, self.night, self.state, self.state['failed'], self.now)

        self.assertEqual(self.state['stage'], 'failed')
        self.assertTrue(result.startswith('failed'))

    def test_the_pin_stays_while_a_session_keeps_running(self):
        (self.fake / 'kill_on_stop').unlink()
        self.mixed_listing({'w1': self.process()})

        result = night.end_night(self.root, self.night, self.state, 'limit', self.now)

        self.assertEqual(self.state['stage'], 'ending')
        self.unpinned.assert_not_called()
        self.assertIn('still running: w1', result)

    def test_recorded_descendants_end_but_other_processes_stay(self):
        session = self.process(with_child=True)
        outsider = self.process()
        child = night.descendants(night.process_tree(), session.pid)[0][0]
        self.mixed_listing({'w1': session})

        night.end_night(self.root, self.night, self.state, 'limit', self.now)

        self.assertEqual(night.turns.process_start(child), '')
        self.assertIsNone(outsider.poll())

    def test_a_descendant_that_ends_by_itself_does_not_spare_the_others(self):
        session = self.process()
        self.mixed_listing({'w1': session})
        starts = {901: 'gone', 902: 'stays'}
        sent = []

        def kill(pid, signal_number):
            if pid == 901:
                raise ProcessLookupError(pid)
            sent.append(pid)
        with mock.patch.object(night, 'process_tree', return_value={session.pid: list(starts.items())}), \
                mock.patch.object(night.turns, 'process_start', side_effect=lambda pid: starts.get(pid, '')), \
                mock.patch.object(night.os, 'kill', side_effect=kill):
            night.stop_sessions(self.state, json.loads((self.fake / 'agents.json').read_text()))

        self.assertIn(902, sent)

    def test_descendants_are_recorded_with_the_start_time_the_turns_compare(self):
        child = self.process()
        with mock.patch.dict(os.environ, {'LANG': 'ko_KR.UTF-8', 'LC_ALL': 'ko_KR.UTF-8'}):
            recorded = dict(night.process_tree()[os.getpid()])
        with mock.patch.dict(os.environ, {'LANG': '', 'LC_ALL': ''}):
            compared = night.turns.process_start(child.pid)

        self.assertEqual(recorded[child.pid], compared)

    def test_a_commit_turn_held_by_a_stopped_session_needs_recovery(self):
        session = self.process()
        self.mixed_listing({'w1': session})
        turns = night.turns
        holder = {'session': 'w1-full', 'name': f'night-{self.night}-w1', 'pid': session.pid,
                  'started': night.turns.process_start(session.pid), 'what': 'commit', 'folder': None}
        turns.take(self.root, 'commit', holder)

        night.end_night(self.root, self.night, self.state, 'limit', self.now)
        session.wait(5)

        commit = turns.read(self.root, 'commit')
        self.assertEqual(commit['recovery'], 'needed')
        self.assertFalse(commit['closed'])

    def test_a_phone_turn_held_by_a_stopped_session_starts_the_restore(self):
        session = self.process()
        self.mixed_listing({'w1': session})
        turns = night.turns
        holder = {'session': 'w1-full', 'name': f'night-{self.night}-w1', 'pid': session.pid,
                  'started': night.turns.process_start(session.pid), 'what': 'phone', 'folder': '/runs/phone-1'}
        turns.take(self.root, 'phone', holder)

        with mock.patch.object(night, 'start_restore') as started:
            night.end_night(self.root, self.night, self.state, 'limit', self.now)

        started.assert_called_once_with(self.root, self.night, '/runs/phone-1')
        with mock.patch.object(night, 'subprocess') as fake:
            night.start_restore(self.root, self.night, '/runs/phone-1')
        self.assertEqual(turns.read(self.root, 'phone')['recovery'], 'restoring')
        self.assertEqual(fake.Popen.call_args[0][0][-3:], ['restore-phone', '--folder', '/runs/phone-1'])

    def test_sessions_this_device_did_not_start_end_the_night_but_are_never_stopped(self):
        listing = [{'sessionId': 'x1-full', 'kind': 'interactive', 'cwd': str(self.spoblock / 'app'), 'name': 'git-2',
                    'startedAt': (self.now - 2) * 1000},
                   {'id': 'x2', 'kind': 'background', 'cwd': str(self.spoblock), 'name': 'night-fake',
                    'startedAt': (self.now - 2) * 1000},
                   {'sessionId': 'x3-full', 'kind': 'interactive', 'cwd': str(self.root), 'name': 'git-3',
                    'startedAt': (self.now - 2) * 1000},
                   {'sessionId': 'x4-full', 'kind': 'interactive', 'cwd': str(self.spoblock), 'name': 'git-4',
                    'startedAt': (self.now - 3600) * 1000},
                   {'sessionId': 'x5-full', 'kind': 'interactive', 'cwd': str(self.spoblock),
                    'startedAt': (self.now - 2) * 1000}]

        self.assertEqual(night.foreign_sessions(self.state, listing), ['git-2', 'night-fake', 'x5-full'])
        self.set_agents(listing)
        night.end_night(self.root, self.night, self.state, 'foreign session', self.now)
        self.assertEqual([call for call in self.calls() if call[0] == 'stop'], [])


class WakeTest(SessionsTest):
    def setUp(self):
        super().setUp()
        night.write_permit(self.root, self.now + 300)
        self.session = self.process()
        self.set_agents([{'id': 'w1', 'sessionId': 'w1-full', 'kind': 'background', 'pid': self.session.pid,
                          'name': f'night-{self.night}-w1', 'cwd': str(self.spoblock), 'startedAt': 0},
                         {'sessionId': 'u1-full', 'kind': 'interactive', 'status': 'idle', 'pid': os.getpid(),
                          'name': 'git-1', 'cwd': '/tmp', 'startedAt': 0}])
        self.state['sessions']['w1'] = {'name': f'night-{self.night}-w1', 'role': 'worker', 'session': 'w1-full'}
        self.transcript('w1-full', [{'type': 'user', 'message': {'content': 'go'}}], age=120)
        (self.root / 'gate.log').write_text(f'{int(self.now) - 120} PreToolUse w1-full stop\n')

    def test_a_session_stopped_by_the_permit_is_woken_once_with_the_check_first(self):
        woken = night.wake(self.root, self.night, self.state, self.now)

        self.assertEqual(woken, [f'night-{self.night}-w1: permit'])
        self.assertEqual(self.calls(), [['stop', 'w1'], ['--bg', '--resume', 'w1', night.CHECK_PROMPT],
                                        ['--bg', '--resume', 'w1', night.CONTINUE_PROMPT]])
        self.assertEqual(night.wake(self.root, self.night, self.state, self.now + 60), [])
        self.assertEqual(len(self.calls()), 3)

    def test_no_wake_without_a_permit_or_before_a_minute_idle(self):
        night.revoke_permit(self.root)
        self.assertEqual(night.wake(self.root, self.night, self.state, self.now), [])
        night.write_permit(self.root, self.now + 300)
        self.transcript('w1-full', [{'type': 'user', 'message': {'content': 'go'}}], age=10)
        self.assertEqual(night.wake(self.root, self.night, self.state, self.now), [])
        self.assertEqual(self.calls(), [])

    def test_a_woken_coordinator_without_hooks_fails_the_night(self):
        self.state['sessions']['w1']['role'] = 'coord'
        (self.fake / 'hooks').write_text('UserPromptSubmit')

        night.wake(self.root, self.night, self.state, self.now)

        self.assertIn('coordinator', self.state['failed'])

    def resume_times_out(self):
        real = night.claude

        def claude(*args, **options):
            if '--resume' in args:
                raise subprocess.TimeoutExpired('claude', 60)
            return real(*args, **options)
        return mock.patch.object(night, 'claude', side_effect=claude)

    def test_a_wake_whose_resume_timed_out_is_tried_again_on_the_next_tick(self):
        with self.resume_times_out(), self.assertRaises(subprocess.TimeoutExpired):
            night.wake(self.root, self.night, self.state, self.now)

        self.assertEqual(night.wake(self.root, self.night, self.state, self.now + 60),
                         [f'night-{self.night}-w1: permit'])

    def test_a_coordinator_end_counts_only_once_its_resume_went_out(self):
        self.state['sessions']['w1']['role'] = 'coord'
        done = {'type': 'assistant', 'message': {'stop_reason': 'end_turn', 'content': [{'type': 'text', 'text': 'x'}]}}
        self.transcript('w1-full', [done], age=130)
        (self.root / 'gate.log').write_text(f'{int(self.now) - 130} Stop w1-full ok\n')

        with self.resume_times_out(), self.assertRaises(subprocess.TimeoutExpired):
            night.wake(self.root, self.night, self.state, self.now)
        self.assertEqual(self.state['coord_ends'], 0)
        night.wake(self.root, self.night, self.state, self.now + 60)

        self.assertEqual(self.state['coord_ends'], 1)
        self.assertNotIn('failed', self.state)

    def test_after_turning_off_only_a_session_holding_the_commit_turn_is_woken(self):
        off = {'enabled': False}
        night.wake_step(self.root, self.night, self.state, off, self.now, {})
        self.assertEqual(self.calls(), [])

        night.turns.take(self.root, 'commit', {'session': 'w1-full', 'name': f'night-{self.night}-w1',
                                               'pid': self.session.pid, 'what': 'commit', 'folder': None,
                                               'started': night.turns.process_start(self.session.pid)})
        night.wake_step(self.root, self.night, self.state, off, self.now, {})
        self.assertIn(['--bg', '--resume', 'w1', night.CONTINUE_PROMPT], self.calls())

    def test_the_continue_prompt_waits_for_the_check_hooks(self):
        (self.fake / 'hooks').write_text('UserPromptSubmit')

        woken = night.wake(self.root, self.night, self.state, self.now)

        self.assertIn('hooks did not run', woken[0])
        self.assertNotIn(['--bg', '--resume', 'w1', night.CONTINUE_PROMPT], self.calls())
        self.assertIn('failed', self.state['sessions']['w1'])


class RestorePhoneTest(Folder):
    def setUp(self):
        super().setUp()
        self.tools = self.root / 'tools'
        sdk = self.root / 'sdk/platform-tools'
        for folder in (self.tools, sdk):
            folder.mkdir(parents=True)
        self.log = self.root / 'calls.log'
        self.script(self.tools / 'adb_wait.py', 'print("phone ready")')
        self.script(self.tools / 'copies.py', 'print("restored and verified: x" if sys.argv[-1] == "end" else "ok")')
        self.script(sdk / 'adb', 'print("package:com.app.v1\\npackage:com.app.old")', executable=True)
        self.folder = self.root / 'phone-run'
        self.folder.mkdir()
        (self.folder / 'phone.json').write_text(json.dumps({'sdk': str(self.root / 'sdk'), 'app': 'com.app',
                                                            'ended': False}))
        self.patch(mock.patch.object(night, 'PHONE_TEST', self.tools))
        self.turns = night.turns
        self.turns.change(self.root, 'phone', lambda data: data.update(
            holder={'name': 'night-w1', 'session': 's', 'pid': 1, 'started': '', 'what': '', 'folder': None},
            recovery='restoring'))

    def script(self, path, body, executable=False):
        header = f'#!{sys.executable}\n' if executable else ''
        path.write_text(f'{header}import sys\nopen({str(self.log)!r}, "a").write(" ".join([sys.argv[0].split("/")[-1]]'
                        f' + sys.argv[1:]) + "\\n")\n{body}\n')
        if executable:
            path.chmod(0o755)

    def restore(self):
        with contextlib.redirect_stdout(io.StringIO()):
            return night.restore_phone(self.root, self.folder)

    def test_restore_returns_accessibility_keeps_every_copy_and_frees_the_turn(self):
        self.assertEqual(self.restore(), 0)

        calls = self.log.read_text().splitlines()
        folder = f'--folder {self.folder}'
        self.assertEqual(calls, [f'adb_wait.py --sdk {self.root / "sdk"} --timeout 60',
                                 'adb shell pm list packages com.app.', f'copies.py {folder} use app',
                                 f'copies.py {folder} remove --keep v1 old', f'copies.py {folder} end'])
        self.assertIsNone(self.turns.read(self.root, 'phone')['holder'])

    def test_a_failed_end_leaves_the_turn_needing_recovery(self):
        self.script(self.tools / 'copies.py', 'print("ok")')

        self.assertEqual(self.restore(), 1)

        self.assertEqual(self.turns.read(self.root, 'phone')['recovery'], 'needed')

    def test_an_unexpected_failure_leaves_the_turn_needing_recovery_not_restoring(self):
        for broken in ('{', json.dumps({'sdk': str(self.root / 'no-sdk'), 'app': 'com.app', 'ended': False})):
            (self.folder / 'phone.json').write_text(broken)
            self.turns.mark(self.root, 'phone', 'restoring')

            self.assertEqual(self.restore(), 1, broken)

            self.assertEqual(self.turns.read(self.root, 'phone')['recovery'], 'needed', broken)

    def test_a_failed_restore_is_announced(self):
        self.script(self.tools / 'copies.py', 'print("ok")')

        self.restore()

        night.notify.assert_called_once()
        self.assertIn('폰', night.notify.call_args[0][0] + night.notify.call_args[0][1])

    def test_the_restore_gives_up_after_its_time_limit(self):
        self.script(self.tools / 'adb_wait.py', 'import time; time.sleep(5)')

        with mock.patch.object(night, 'RESTORE_SECONDS', 1):
            self.assertEqual(self.restore(), 1)

        self.assertEqual(self.turns.read(self.root, 'phone')['recovery'], 'needed')
        night.notify.assert_called_once_with('밤 작업 폰 되돌리기 실패', 'phone-run: TimeoutExpired')

    def test_an_ended_or_missing_phone_test_has_nothing_to_restore(self):
        (self.folder / 'phone.json').unlink()

        self.assertEqual(self.restore(), 0)

        self.assertFalse(self.log.exists())
        self.assertIsNone(self.turns.read(self.root, 'phone')['holder'])

class TickTest(Folder):
    night = '2026-12-31'

    def setUp(self):
        super().setUp()
        self.switcher = self.root / 'switcher'
        self.switcher.mkdir(mode=0o700)
        (self.switcher / 'config.json').write_text(json.dumps(CONFIG))
        self.resets = ts('2027-01-02T03:00:00')
        self.company_resets = ts('2027-01-03T20:00:00')
        self.listing = []
        self.launched = []
        patches = [mock.patch.object(night, 'SWITCHER_STATE', self.switcher),
                   mock.patch.object(night, 'launchd_loaded', return_value=True),
                   mock.patch.object(night, 'agents', side_effect=lambda: self.listing),
                   mock.patch.object(night, 'idle_seconds', return_value=3600),
                   mock.patch.object(night, 'daemon_running', return_value=False),
                   mock.patch.object(night, 'PROJECTS', self.root / 'projects'),
                   mock.patch.object(night, 'launch', side_effect=lambda *args: self.launched.append(args) or True)]
        self.patch(*patches)

    def runtime(self, now, personal=30, company=40, checked=None, **extra):
        checked = now - 30 if checked is None else checked
        data = {'usage': {PERSONAL: usage_entry(personal, self.resets, checked),
                          COMPANY: usage_entry(company, self.company_resets, checked)}, **extra}
        (self.switcher / 'runtime.json').write_text(json.dumps(data))

    def confirm_pin(self, now, personal=30, **extra):
        state = night.load_state(self.root, self.night)
        self.runtime(now, personal, preference_at=state['pin']['requested_at'], active=PERSONAL,
                     reason='account_pinned', **extra)

    def tick(self, now):
        night.tick(self.root, now)
        return night.load_state(self.root, self.night)

    def permit_until(self):
        permit = self.root / 'permit'
        return permit.stat().st_mtime if permit.exists() else None

    def start_night(self, clock='01:00:30'):
        now = ts(f'{self.night}T{clock}')
        self.runtime(now - 600)
        self.assertEqual(self.tick(now)['stage'], 'starting')
        now += 60
        self.runtime(now)
        self.assertEqual(self.tick(now)['stage'], 'pinning')
        now += 60
        self.confirm_pin(now)
        self.assertEqual(self.tick(now)['stage'], 'working')
        return now

    def setUpControl(self, enabled=True):
        night.update_control(self.root, enabled=enabled)

    def test_the_night_starts_after_fresh_values_a_confirmed_pin_and_a_first_permit(self):
        self.setUpControl()

        now = self.start_night()

        state = night.load_state(self.root, self.night)
        self.assertTrue(json.loads((self.switcher / 'usage_request.json').read_text())['requested_at'])
        self.assertEqual(json.loads((self.switcher / 'preference.json').read_text())['preferred'], PERSONAL)
        self.assertEqual(state['weeks'][0]['P0'], 30)
        self.assertTrue(state['weeks'][0]['spoken_allowed'])
        self.assertLessEqual(self.permit_until(), now + 600)
        self.assertEqual(self.launched[0][3:5], (f'night-{self.night}-coord', 'coord'))

    def test_nothing_starts_while_off_before_one_or_while_the_user_is_around(self):
        now = ts(f'{self.night}T01:10:00')
        self.runtime(now)
        self.assertEqual(self.tick(now)['stage'], 'waiting')
        self.setUpControl()
        self.assertEqual(self.tick(ts(f'{self.night}T00:59:00'))['stage'], 'waiting')
        self.listing = [{'sessionId': 'u1-full', 'kind': 'interactive', 'status': 'busy',
                         'cwd': str(Path.home() / 'git/x'), 'name': 'git-1'}]
        with mock.patch.object(night, 'idle_seconds', return_value=60):
            state = self.tick(now)
        self.assertEqual(state['stage'], 'waiting')
        self.assertEqual(state['waiting_for'], ['the user used the Mac within 20 minutes', 'busy session git-1'])
        self.assertFalse((self.switcher / 'preference.json').exists())

    def test_the_start_conditions_are_checked_again_right_before_the_pin(self):
        self.setUpControl()
        now = ts(f'{self.night}T01:00:30')
        self.runtime(now - 600)
        self.assertEqual(self.tick(now)['stage'], 'starting')
        self.runtime(now + 60)

        with mock.patch.object(night, 'idle_seconds', return_value=30):
            state = self.tick(now + 60)

        self.assertEqual(state['stage'], 'waiting')
        self.assertEqual(state['waiting_for'], ['the user used the Mac within 20 minutes'])
        self.assertFalse((self.switcher / 'preference.json').exists())

    def test_turning_off_while_the_pin_waits_for_confirmation_releases_it_at_once(self):
        self.setUpControl()
        now = ts(f'{self.night}T01:00:30')
        self.runtime(now - 600)
        self.tick(now)
        self.runtime(now + 60)
        self.assertEqual(self.tick(now + 60)['stage'], 'pinning')
        night.update_control(self.root, enabled=False)

        state = self.tick(now + 120)

        self.assertEqual(state['stage'], 'waiting')
        self.assertEqual(json.loads((self.switcher / 'preference.json').read_text()), {})

    def test_a_session_that_stopped_on_a_usage_limit_blocks_the_start(self):
        self.setUpControl()
        projects = self.root / 'projects'
        folder = projects / '-x'
        folder.mkdir(parents=True)
        error = {'type': 'assistant', 'isApiErrorMessage': True, 'apiError': 'usage_limit_reached',
                 'timestamp': '2026-12-30T15:00:00Z', 'message': {'content': [{'type': 'text', 'text': 'limit'}]}}
        (folder / 'u2-full.jsonl').write_text(json.dumps(error) + '\n')
        self.listing = [{'sessionId': 'u2-full', 'kind': 'interactive', 'status': 'idle', 'cwd': '/x',
                         'name': 'git-2'}]
        now = ts(f'{self.night}T01:10:00')
        self.runtime(now)

        with mock.patch.object(night, 'PROJECTS', projects):
            state = self.tick(now)

        self.assertEqual(state['waiting_for'], ['session git-2 stopped on a usage limit'])

    def test_a_night_not_ready_by_half_past_three_is_skipped_and_the_pin_released(self):
        self.setUpControl()
        now = self.start_night()
        state = night.load_state(self.root, self.night)
        state['stage'] = 'pinning'
        night.save_state(self.root, self.night, state)

        state = self.tick(ts(f'{self.night}T03:30:00'))

        self.assertEqual(state['stage'], 'skipped')
        self.assertEqual(json.loads((self.switcher / 'preference.json').read_text()), {})

    def test_turning_on_again_after_the_window_still_releases_a_pin_left_waiting(self):
        self.setUpControl()
        self.start_night()
        state = night.load_state(self.root, self.night)
        state['stage'] = 'pinning'
        night.save_state(self.root, self.night, state)
        self.run_night('on', now=f'{self.night}T03:40')

        state = self.tick(ts(f'{self.night}T03:40:30'))

        self.assertEqual(state['stage'], 'skipped')
        self.assertEqual(json.loads((self.switcher / 'preference.json').read_text()), {})

    def test_a_coordinator_that_did_not_start_fails_the_night(self):
        self.setUpControl()
        with mock.patch.object(night, 'launch', side_effect=RuntimeError('claude --bg did not start')):
            now = ts(f'{self.night}T01:00:30')
            self.runtime(now - 600)
            self.tick(now)
            self.runtime(now + 60)
            self.tick(now + 60)
            self.confirm_pin(now + 120)
            self.tick(now + 120)
            self.confirm_pin(now + 180)
            state = self.tick(now + 180)

        self.assertEqual(state['stage'], 'failed')
        self.assertIn('coordinator', state['end']['reason'])

    def test_a_blocked_window_holds_back_the_first_permit(self):
        self.setUpControl()
        now = ts(f'{self.night}T01:00:30')
        self.runtime(now - 600)
        self.tick(now)
        self.runtime(now + 60)
        self.tick(now + 60)
        self.confirm_pin(now + 120)
        data = json.loads((self.switcher / 'runtime.json').read_text())
        data['usage'][PERSONAL]['windows'][0]['blocked'] = True
        (self.switcher / 'runtime.json').write_text(json.dumps(data))

        state = self.tick(now + 120)

        self.assertEqual(state['stage'], 'pinning')
        self.assertIsNone(self.permit_until())
        self.assertEqual(self.launched, [])

    def test_too_little_budget_rests_the_night(self):
        self.setUpControl()
        now = ts(f'{self.night}T01:00:30')
        self.runtime(now - 600, personal=88)
        self.tick(now)
        self.runtime(now + 60, personal=88)

        state = self.tick(now + 60)

        self.assertEqual(state['stage'], 'starting')
        self.assertIn('cannot carry a 10-minute permit', state['rest_reason'])

    def test_each_tick_extends_the_permit_from_the_value_time_and_ends_on_the_limit_line(self):
        self.setUpControl()
        now = self.start_night() + 60
        self.confirm_pin(now, checked=now - 10)
        self.tick(now)
        self.assertEqual(self.permit_until(), now - 10 + 600)
        limit = night.load_state(self.root, self.night)['weeks'][-1]['limit']

        self.confirm_pin(now + 60, personal=limit - 1, checked=now + 50)
        state = self.tick(now + 60)

        self.assertIsNone(self.permit_until())
        self.assertIn('limit line', state['end']['reason'])
        self.assertEqual(state['stage'], 'ended')
        self.assertEqual(json.loads((self.switcher / 'preference.json').read_text()), {})

    def test_a_failing_step_never_extends_the_permit(self):
        self.setUpControl()
        now = self.start_night() + 60
        before = self.permit_until()
        self.confirm_pin(now)

        with mock.patch.object(night, 'spent', side_effect=OSError('disk')):
            self.tick(now)
        (self.switcher / 'runtime.json').write_text('{')
        self.tick(now + 60)

        self.assertEqual(self.permit_until(), before)
        log = (self.root / self.night / 'tick.log').read_text()
        self.assertIn('govern failed: OSError', log)
        self.assertIn('observe failed', log)

    def test_a_count_that_fails_every_tick_still_ends_the_night_and_releases_the_pin(self):
        self.setUpControl()
        now = self.start_night()
        with mock.patch.object(night, 'spent', side_effect=ValueError('torn transcript line')):
            for minute in range(1, 45):
                self.confirm_pin(now + minute * 60)
                state = self.tick(now + minute * 60)

        self.assertEqual(state['stage'], 'ended')
        self.assertEqual(state['end']['reason'], 'paused for 30 minutes')
        self.assertEqual(json.loads((self.switcher / 'preference.json').read_text()), {})
        self.assertIn('미확인', '\n'.join(night.usage_section(state)))

    def test_turning_off_ends_the_night_even_when_the_count_fails(self):
        self.setUpControl()
        now = self.start_night() + 60
        night.update_control(self.root, enabled=False)

        with mock.patch.object(night, 'spent', side_effect=ValueError('torn transcript line')):
            self.tick(now)
            state = self.tick(now + 60)

        self.assertEqual(state['stage'], 'ended')
        self.assertEqual(state['end']['reason'], 'turned off')

    def test_turning_off_again_waits_for_the_commit_from_the_last_turn_off(self):
        self.setUpControl()
        now = self.start_night() + 60
        with mock.patch.object(night, 'commit_holders', return_value=['w1']):
            night.update_control(self.root, enabled=False)
            self.confirm_pin(now)
            self.tick(now)
            night.update_control(self.root, enabled=True)
            self.confirm_pin(now + 60)
            self.tick(now + 60)
            night.update_control(self.root, enabled=False)
            self.confirm_pin(now + 1200)
            state = self.tick(now + 1200)

        self.assertNotIn('end', state)

    def test_a_night_left_running_past_its_date_is_ended_and_its_pin_released_the_next_day(self):
        self.setUpControl()
        self.start_night()

        night.tick(self.root, ts('2027-01-01T10:00:00'))

        self.assertEqual(night.load_state(self.root, self.night)['stage'], 'ended')
        self.assertEqual(json.loads((self.switcher / 'preference.json').read_text()), {})
        self.assertFalse((self.root / 'pin.json').exists())

    def test_a_pin_still_held_for_another_night_blocks_the_start(self):
        night.write_json(self.root / 'pin.json', {'requested_at': 1.0, 'night': '2026-12-30'})

        blockers = night.start_blockers(self.root, ts(f'{self.night}T01:10:00'))

        self.assertIn('the account pin of night 2026-12-30 is still held', blockers)

    def test_unreadable_or_unconfirmed_values_let_the_permit_lapse(self):
        self.setUpControl()
        now = self.start_night() + 60
        before = self.permit_until()
        state = night.load_state(self.root, self.night)
        unconfirmed = {'preference_at': state['pin']['requested_at'], 'active': COMPANY, 'reason': 'account_pinned'}
        for runtime in (None, unconfirmed):
            if runtime:
                self.runtime(now, **runtime)
            else:
                (self.switcher / 'runtime.json').write_text('{}')
            state = self.tick(now)
            self.assertEqual(self.permit_until(), before)
            self.assertEqual(state['stage'], 'working')

    def test_a_new_value_that_cannot_carry_a_minute_removes_the_longer_permit_left_from_before(self):
        self.setUpControl()
        now = self.start_night() + 60
        self.assertGreater(self.permit_until(), now + 300)
        limit = night.load_state(self.root, self.night)['weeks'][-1]['limit']

        self.confirm_pin(now, personal=limit - 2.5, checked=now - 150)
        state = self.tick(now)

        self.assertEqual(state['stage'], 'wrapping')
        self.assertIsNone(self.permit_until())

    def test_turning_off_wraps_up_and_ends_once_no_session_holds_a_commit(self):
        self.setUpControl()
        now = self.start_night() + 60
        night.update_control(self.root, enabled=False)
        self.confirm_pin(now)

        state = self.tick(now)

        self.assertEqual(state['end']['reason'], 'turned off')

    def test_a_rising_company_value_ends_the_night(self):
        self.setUpControl()
        now = self.start_night() + 60
        self.confirm_pin(now)
        data = json.loads((self.switcher / 'runtime.json').read_text())
        data['usage'][COMPANY]['windows'][0]['percent'] = 41
        (self.switcher / 'runtime.json').write_text(json.dumps(data))

        self.assertIn('company account', self.tick(now)['end']['reason'])

    def test_a_night_started_without_a_company_value_watches_the_first_one_that_comes(self):
        self.setUpControl()
        now = ts(f'{self.night}T01:00:30')

        def runtime(at, company=None, **extra):
            entry = usage_entry(company or 40, self.company_resets, at - 30, stale=None if company else 'http 429')
            self.runtime(at, **extra)
            data = json.loads((self.switcher / 'runtime.json').read_text())
            data['usage'][COMPANY] = entry
            (self.switcher / 'runtime.json').write_text(json.dumps(data))
        runtime(now - 600)
        self.tick(now)
        runtime(now + 60)
        self.tick(now + 60)
        runtime(now + 400)
        self.assertEqual(self.tick(now + 400)['stage'], 'pinning')
        pinned = {'preference_at': night.load_state(self.root, self.night)['pin']['requested_at'],
                  'active': PERSONAL, 'reason': 'account_pinned'}
        runtime(now + 460, **pinned)
        self.assertIsNone(self.tick(now + 460)['company0'])

        runtime(now + 520, company=40, **pinned)
        self.assertEqual(self.tick(now + 520)['stage'], 'working')
        runtime(now + 580, company=41, **pinned)
        state = self.tick(now + 580)

        self.assertIn('company account', state['end']['reason'])

    def test_a_new_week_during_the_night_starts_a_new_line_without_the_spoken_limit(self):
        self.setUpControl()
        self.resets = ts(f'{self.night}T03:00:00')
        self.start_night()
        later = self.resets + 120
        self.resets = ts('2027-01-07T03:00:00')
        self.confirm_pin(later, personal=1, checked=later - 10)

        state = self.tick(later)

        self.assertEqual(len(state['weeks']), 2)
        self.assertFalse(state['weeks'][1]['spoken_allowed'])
        self.assertEqual(state['weeks'][1]['P0'], 1)
        self.assertEqual(self.permit_until(), later - 10 + 600)

    def test_a_night_that_starts_in_a_week_begun_after_one_ignores_the_spoken_limit(self):
        self.setUpControl()
        night.update_control(self.root, spoken={'value': 'all', 'night': self.night})
        self.resets = ts('2027-01-07T03:00:00')

        self.start_night('03:10:30')

        week = night.load_state(self.root, self.night)['weeks'][0]
        self.assertFalse(week['spoken_allowed'])
        self.assertLess(week['limit'], night.CAP)

    def test_a_week_that_turns_while_the_pin_is_confirmed_starts_over_without_a_permit(self):
        self.setUpControl()
        self.resets = ts(f'{self.night}T03:00:00')
        now = ts(f'{self.night}T02:56:30')
        self.runtime(now - 600)
        self.tick(now)
        self.runtime(now + 60)
        self.assertEqual(self.tick(now + 60)['stage'], 'pinning')
        self.resets = ts('2027-01-07T03:00:00')
        later = ts(f'{self.night}T03:01:00')
        self.confirm_pin(later, personal=0, checked=later - 10)

        state = self.tick(later)

        self.assertEqual(state['stage'], 'waiting')
        self.assertIsNone(self.permit_until())
        self.assertEqual(self.launched, [])

    def test_a_held_lock_skips_the_tick(self):
        with night.night_lock(self.root, True):
            night.tick(self.root, time.time())

        self.assertFalse((self.root / 'last-tick').exists())

    def test_an_orphaned_pin_waits_for_the_owner_nights_sessions(self):
        self.setUpControl()
        self.start_night()
        state = night.load_state(self.root, self.night)
        later = ts(f'{self.night}T09:30:00')
        state.update(stage='ending', end={'reason': 'limit', 'at': later - 3600})
        self.listing = [{'id': 'c1', 'kind': 'background', 'pid': os.getpid(), 'name': f'night-{self.night}-coord'}]
        state['sessions'] = {'c1': {'name': f'night-{self.night}-coord', 'role': 'coord'}}
        night.save_state(self.root, self.night, state)

        with mock.patch.object(night, 'end_night'):
            night.tick(self.root, later)

        self.assertTrue((self.root / 'pin.json').exists())
        state = night.load_state(self.root, self.night)
        state['stage'] = 'ended'
        night.save_state(self.root, self.night, state)
        self.listing = []
        night.tick(self.root, later + 60)
        self.assertFalse((self.root / 'pin.json').exists())

    def test_status_and_the_morning_report_share_the_night_record(self):
        self.setUpControl()
        now = self.start_night()
        (self.root / self.night / 'done.md').write_text('- card A\n')

        text = night.status_text(self.root, now)

        self.assertIn('밤 작업: 켜짐', text)
        self.assertIn('지금 단계: 일함', text)
        self.assertIn('## 4. 끝낸 카드\n- card A', text)
        self.assertIn('판정 값 30%(실제 30~31%) 미확인', text)
        self.assertEqual((self.root / self.night / 'morning.md').read_text().splitlines()[0],
                         f'# {self.night} 밤 작업 아침 보고')

    def test_the_morning_report_stays_open_while_the_phone_is_being_restored(self):
        self.setUpControl()
        now = self.start_night()
        state = night.load_state(self.root, self.night)
        state.update(stage='ended', end={'reason': 'x', 'at': now, 'spent': 0, 'calls': 0},
                     after_end={'percent': 30.0, 'resets_at': self.resets, 'checked_at': now + 60})
        night.save_state(self.root, self.night, state)
        night.turns.change(self.root, 'phone', lambda data: data.update(
            holder={'name': 'night-w1', 'session': 's', 'pid': 1, 'started': '', 'what': '', 'folder': '/x'},
            recovery='restoring'))

        self.assertNotIn('report_final', self.tick(now + 120))
        night.turns.release(self.root, 'phone')
        self.assertTrue(self.tick(now + 180)['report_final'])

    def test_a_night_without_a_tick_in_the_start_window_is_skipped_and_announced_once(self):
        self.setUpControl()
        self.runtime(ts(f'{self.night}T09:00:00'))

        state = self.tick(ts(f'{self.night}T09:00:30'))
        self.tick(ts(f'{self.night}T09:01:30'))

        self.assertEqual(state['skip_reason'], 'no tick ran between 01:00 and 03:30')
        night.notify.assert_called_once_with('밤 작업을 건너뜀', 'no tick ran between 01:00 and 03:30')

    def test_turning_on_after_the_start_window_waits_for_the_next_night_without_a_skip_notice(self):
        self.run_night('on', now=f'{self.night}T14:00')
        self.runtime(ts(f'{self.night}T14:00:00'))

        state = self.tick(ts(f'{self.night}T14:00:30'))

        self.assertEqual(state['stage'], 'waiting')
        night.notify.assert_not_called()

    def test_turning_on_inside_the_start_window_starts_that_night(self):
        self.run_night('on', now=f'{self.night}T02:00')
        self.runtime(ts(f'{self.night}T02:00:00'))

        self.assertEqual(self.tick(ts(f'{self.night}T02:00:30'))['stage'], 'starting')

    def test_old_gate_lines_are_pruned(self):
        now = time.time()
        (self.root / 'gate.log').write_text(f'{int(now) - 15 * 86400} Stop a ok\n{int(now)} Stop b ok\n')

        night.prune_gate_log(self.root, now)

        self.assertEqual((self.root / 'gate.log').read_text(), f'{int(now)} Stop b ok\n')


class VerdictTest(unittest.TestCase):
    def test_the_first_value_after_the_end_passes_fails_or_stays_unknown(self):
        self.assertEqual(night.verdict(29, 30.5), '통과')
        self.assertEqual(night.verdict(31, 30.5), '넘침')
        self.assertEqual(night.verdict(30, 30.5), '미확인')


    def test_a_value_after_the_end_from_a_new_week_does_not_pass_the_old_week(self):
        week = {'P0': 20, 'resets_at': 1000, 'spent_at_start': 0, 'budget': 10, 'spoken_allowed': False,
                'limit': 30.0, 'max_P': 25}
        state = {'weeks': [week], 'after_end': {'percent': 1.0, 'resets_at': 1000 + 7 * 86400}}

        self.assertIn('판정 값 25%(실제 25~26%) 미확인', '\n'.join(night.usage_section(state)))


class InstallTest(Folder):
    def test_install_registers_the_tick_with_night_work_off(self):
        night.update_control(self.root, enabled=True)
        plist = self.root / 'agent.plist'
        with mock.patch.object(night, 'PLIST', plist), mock.patch.object(night.subprocess, 'run') as run:
            night.install(self.root)

        data = night.plistlib.loads(plist.read_bytes())
        self.assertFalse(night.load_control(self.root)['enabled'])
        self.assertEqual(data['ProgramArguments'][0], night.PYTHON)
        self.assertEqual(data['ProgramArguments'][-3:], ['--root', str(self.root), 'tick'])
        self.assertEqual((data['StartInterval'], data['RunAtLoad']), (60, True))
        self.assertEqual(run.call_args[0][0][:2], ['/bin/launchctl', 'bootstrap'])

    def test_uninstall_refuses_while_night_sessions_run(self):
        state = night.load_state(self.root, night.night_of(time.time()))
        state['sessions'] = {'w1': {'name': 'night-x-w1', 'role': 'worker'}}
        night.save_state(self.root, night.night_of(time.time()), state)
        listing = [{'id': 'w1', 'kind': 'background', 'pid': os.getpid(), 'name': 'night-x-w1'}]
        with mock.patch.object(night, 'agents', return_value=listing), self.assertRaisesRegex(SystemExit, '도는 중'):
            night.uninstall(self.root, time.time())


class StatuslineTest(Folder):
    def run_line(self):
        script = HERE.parents[2] / 'statusline-command.sh'
        return subprocess.run(['/bin/bash', str(script)], input=json.dumps({'workspace': {'current_dir': '/'}}),
                              capture_output=True, text=True, env={**os.environ, 'NIGHT_WORK_ROOT': str(self.root)},
                              timeout=10).stdout

    def test_the_status_line_warns_only_when_the_tick_is_stale_and_work_is_on_or_pinned(self):
        self.assertNotIn('밤 작업', self.run_line())
        night.update_control(self.root, enabled=True)
        self.assertIn('밤 작업 감시 멈춤', self.run_line())
        (self.root / 'pin.json').write_text('{}')
        self.assertIn('규칙 적용', self.run_line())
        (self.root / 'last-tick').touch()
        self.assertNotIn('밤 작업', self.run_line())


if __name__ == '__main__':
    unittest.main()
