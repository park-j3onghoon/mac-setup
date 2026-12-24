import contextlib
import datetime
import importlib.util
import io
import json
import os
from pathlib import Path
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


class ControlTest(Folder):
    def run_night(self, *args, now):
        with mock.patch.object(night.sys, 'argv', ['night.py', '--root', str(self.root), *args]), \
                mock.patch.object(night, 'now_ts', return_value=ts(now)), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            night.main()
        return output.getvalue()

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

    def test_thursday_before_the_reset_is_capped_by_what_the_old_week_has_left(self):
        now = ts('2026-12-31T01:00')

        budget = night.night_budget(now, '2026-12-31', reading(60, self.thursday_reset, now),
                                    reading(40, ts('2027-01-03T20:00'), now), 19)

        self.assertAlmostEqual(budget, 29.52, places=2)

    def test_the_number_of_nights_does_not_depend_on_the_start_minute(self):
        personal = reading(60, self.thursday_reset, 0)
        company = reading(40, self.sunday_reset + 7 * night.DAY, 0)

        before = night.night_budget(ts('2026-12-30T02:59'), '2026-12-30', personal, company, 19)
        after = night.night_budget(ts('2026-12-30T03:01'), '2026-12-30', personal, company, 19)

        self.assertAlmostEqual(before, after, delta=0.05)
        self.assertLess(after, 16)

    def test_an_untrusted_company_value_adds_nothing(self):
        now = ts('2026-12-26T01:00')
        personal = reading(31, self.thursday_reset, now)

        without = night.night_budget(now, '2026-12-26', personal, None, 19)
        at_zero = night.night_budget(now, '2026-12-26', personal, reading(0, self.sunday_reset, now), 19)

        self.assertLess(without, night.REST_BELOW)
        self.assertGreater(at_zero, without)

    def test_a_company_reset_later_than_the_personal_one_counts_only_its_share(self):
        now = ts('2026-12-28T01:00')
        personal = reading(20, self.thursday_reset, now)
        later = reading(40, ts('2027-01-03T20:00'), now)
        t = (self.thursday_reset - now) / night.DAY
        tc = (later['resets_at'] - now) / night.DAY

        budget = night.night_budget(now, '2026-12-28', personal, later, 19)

        self.assertAlmostEqual(budget, (70 + 50 * t / tc - 19 * t) / 4, places=6)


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

        week = night.start_week(personal, budget, 5_000_000, False)

        self.assertEqual(night.limit_line(week, 30), 1 + budget)
        self.assertEqual(night.limit_line(week, 'all'), 1 + budget)
        self.assertLess(budget, 9)


class UsageEstimateTest(unittest.TestCase):
    def test_local_tokens_raise_the_estimate_when_the_server_value_stays(self):
        week = night.start_week(reading(20, 0, 0), 7.5, 1_000_000, True)

        same = night.estimate_usage(week, reading(20, 0, 0), 1_000_000)
        grown = night.estimate_usage(week, reading(20, 0, 0), 1_000_000 + 2 * night.TOKENS_PER_PERCENT)

        self.assertEqual(same, 21)
        self.assertEqual(grown, 23)

    def test_tokens_keep_counting_from_the_start_when_the_server_lags_a_step(self):
        week = night.start_week(reading(20, 0, 0), 7.5, 0, True)

        usage = night.estimate_usage(week, reading(21, 0, 0), 3 * night.TOKENS_PER_PERCENT)

        self.assertEqual(usage, 24)


class PermitTest(unittest.TestCase):
    limit = 29.5

    def permit(self, percent, age_minutes=0, now=None, end_at=None):
        now = now or ts('2026-12-25T02:00')
        personal = reading(percent, ts('2026-12-31T03:00'), now - age_minutes * 60)
        usage = percent + 1
        return night.permit_expiry(now, personal, usage, self.limit, end_at or ts('2026-12-25T08:45')), usage, now

    def test_permit_length_steps_down_as_the_estimate_nears_the_limit(self):
        for percent, minutes in ((25, 10), (26, 6), (27, 3)):
            expiry, usage, now = self.permit(percent)
            self.assertEqual(expiry - now, minutes * 60, percent)
        self.assertTrue(night.wrapping_up(27, 28, self.limit))
        self.assertFalse(night.wrapping_up(26, 27, self.limit))
        self.assertTrue(night.over_limit(28, 29, self.limit))
        self.assertFalse(night.over_limit(27, 28, self.limit))

    def test_a_three_minute_old_value_near_the_limit_gives_no_permit(self):
        self.assertIsNone(self.permit(27, age_minutes=3)[0])
        self.assertEqual(self.permit(25, age_minutes=9)[0] - self.permit(25, age_minutes=9)[2], 60)

    def test_the_permit_never_passes_the_end_ten_minutes_or_the_reset(self):
        expiry, _, now = self.permit(20, now=ts('2026-12-25T08:40'))
        self.assertEqual(expiry, ts('2026-12-25T08:45'))
        now = ts('2026-12-31T02:55')
        personal = reading(20, ts('2026-12-31T03:00'), now)
        self.assertEqual(night.permit_expiry(now, personal, 21, 29.5, ts('2026-12-31T08:45')), ts('2026-12-31T03:00'))
        self.assertIsNone(night.permit_expiry(ts('2026-12-31T02:59:30'), personal, 21, 29.5, ts('2026-12-31T08:45')))

    def test_no_value_age_or_estimate_lets_the_measured_peak_pass_the_limit(self):
        peaks = ((3, 1.18), (6, 2.15), (10, 3.31))
        for percent in range(0, 30):
            for extra in (0, 0.4, 0.9, 1.7):
                for age in range(10):
                    now = ts('2026-12-25T02:00')
                    usage = percent + 1 + extra
                    personal = reading(percent, ts('2026-12-31T03:00'), now - age * 60)
                    expiry = night.permit_expiry(now, personal, usage, self.limit, ts('2026-12-25T08:45'))
                    if expiry is None:
                        continue
                    span = (expiry - personal['checked_at']) / 60
                    peak = next(value for minutes, value in peaks if minutes >= span)
                    self.assertLessEqual(usage + peak, self.limit, (percent, extra, age))

    def test_a_dead_watcher_after_one_permit_cannot_pass_the_limit_with_steps_every_3m10s(self):
        for first_step in range(0, 190, 10):
            now = ts('2026-12-25T02:00')
            actual = 27.8
            personal = reading(math_floor(actual), ts('2026-12-31T03:00'), now)
            expiry = night.permit_expiry(now, personal, personal['percent'] + 1, self.limit, ts('2026-12-25T08:45'))
            steps = [now + first_step + 190 * index for index in range(5)]
            used = actual + sum(1 for moment in steps if moment < expiry)
            self.assertLessEqual(used, self.limit, first_step)


def math_floor(value):
    return float(int(value))


class DailyUsageTest(Folder):
    def write_day(self, day, rows):
        folder = self.root / 'usage'
        folder.mkdir(exist_ok=True)
        with open(folder / f'{day}.jsonl', 'a') as stream:
            for row in rows:
                stream.write(json.dumps(row) + '\n')

    def series(self, rates, resets_at):
        """rates: 날짜마다 두 계정이 함께 쓴 %p. 20분마다 값을 적고, rates에 없는 날은 값이 없다."""
        percent = {'personal': 10.0, 'company': 10.0}
        for day, per_day in sorted(rates.items()):
            rows = []
            for slot in range(72):
                moment = ts(f'{day}T00:10') + slot * 1200
                for account in percent:
                    percent[account] += per_day / 72 / 2
                    rows.append({'account': account, 'checked_at': moment, 'percent': percent[account],
                                 'resets_at': resets_at})
            self.write_day(day, rows)

    def days(self, first, last, skip=(), **special):
        start = datetime.date.fromisoformat(first)
        span = (datetime.date.fromisoformat(last) - start).days + 1
        dates = [(start + datetime.timedelta(days=offset)).isoformat() for offset in range(span)]
        return {day: special.get('d' + day.replace('-', ''), 8) for day in dates if day not in skip}

    def test_the_first_seven_days_use_the_default(self):
        self.series(self.days('2026-12-20', '2026-12-24'), ts('2027-01-31T03:00'))

        self.assertEqual(night.daily_usage(self.root, '2026-12-24'), 19)

    def test_empty_days_take_19_when_the_recorded_average_is_lower(self):
        self.series(self.days('2026-12-10', '2026-12-24', skip={'2026-12-18'}), ts('2027-01-31T03:00'))

        used = night.daily_usage(self.root, '2026-12-24')

        self.assertAlmostEqual(used, (4 * 8 + 3 * 19) / 7, places=6)

    def test_empty_days_take_the_recorded_average_when_it_is_above_19(self):
        rates = self.days('2026-12-10', '2026-12-24', skip={'2026-12-18'}, d20261220=30, d20261221=30, d20261222=30)
        self.series(rates, ts('2027-01-31T03:00'))

        used = night.daily_usage(self.root, '2026-12-24')

        self.assertAlmostEqual(used, (30 * 3 + 8) / 4, places=6)

    def test_a_reset_inside_a_day_adds_the_new_value_instead_of_a_negative_rise(self):
        old, new = ts('2026-12-17T03:00'), ts('2026-12-24T03:00')
        rows = [{'account': 'personal', 'checked_at': ts(moment), 'percent': percent, 'resets_at': resets}
                for moment, percent, resets in (('2026-12-16T23:50', 69, old), ('2026-12-17T00:10', 70, old),
                                                ('2026-12-17T02:10', 72, old), ('2026-12-17T12:10', 5, new),
                                                ('2026-12-17T23:50', 9, new), ('2026-12-18T00:10', 9, new))]

        self.assertEqual(night.day_usage({'personal': rows}, '2026-12-17'), 1 + 2 + 5 + 4)

    def test_a_day_without_values_at_both_edges_is_empty(self):
        rows = [{'account': 'personal', 'checked_at': ts('2026-12-17T00:10'), 'percent': 1, 'resets_at': 0},
                {'account': 'personal', 'checked_at': ts('2026-12-17T15:00'), 'percent': 9, 'resets_at': 0}]

        self.assertIsNone(night.day_usage({'personal': rows}, '2026-12-17'))

    def test_recording_keeps_only_new_values_and_drops_files_older_than_two_weeks(self):
        self.write_day('2026-12-01', [{'account': 'personal', 'checked_at': 1, 'percent': 1, 'resets_at': 2}])
        now = ts('2026-12-24T10:00')
        accounts = {'personal': reading(20, now + night.DAY, now - 5), 'company': None}

        night.record_usage(self.root, accounts, now)
        night.record_usage(self.root, accounts, now + 60)

        lines = (self.root / 'usage/2026-12-24.jsonl').read_text().splitlines()
        self.assertEqual(len(lines), 1)
        self.assertFalse((self.root / 'usage/2026-12-01.jsonl').exists())


class CountTokensTest(Folder):
    def line(self, message_id, output, kind='assistant'):
        usage = {'input_tokens': 10, 'cache_creation_input_tokens': 100, 'cache_read_input_tokens': 1000,
                 'output_tokens': output}
        return json.dumps({'type': kind, 'timestamp': '2026-12-25T01:00:00Z', 'message': {
            'model': 'claude-x', 'id': message_id, 'content': [{'type': 'text', 'text': 'hi'}], 'usage': usage}})

    def test_counts_each_message_once_at_its_largest_counters_and_resumes_after_the_last_full_line(self):
        path = self.root / 'session.jsonl'
        path.write_text('\n'.join([self.line('m1', 5), self.line('m1', 20), self.line('m2', 0),
                                   json.dumps({'type': 'user', 'message': {'content': 'usage'}})]) + '\n'
                        + self.line('m3', 1000)[:40])
        ledger = {}

        first = night.count_tokens(ledger, [path, self.root / 'missing.jsonl'])

        base = 10 + 125 + 100
        self.assertEqual(first, (base + 100) + base)
        with open(path, 'a') as stream:
            stream.write(self.line('m3', 1000)[40:] + '\n')
        self.assertEqual(night.count_tokens(ledger, [path]), first + base + 5000)


class PinTest(Folder):
    def setUp(self):
        super().setUp()
        self.switcher = Path(tempfile.mkdtemp(dir=self.root))
        (self.switcher / 'config.json').write_text(json.dumps(CONFIG))
        self.original = '{"preferred": "work@example.org", "requested_at": 5, "immediate": true}\n'
        (self.switcher / 'preference.json').write_text(self.original)
        for patch in (mock.patch.object(night, 'SWITCHER_STATE', self.switcher),
                      mock.patch.object(night, 'launchd_loaded', return_value=True)):
            patch.start()
            self.addCleanup(patch.stop)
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


if __name__ == '__main__':
    unittest.main()
