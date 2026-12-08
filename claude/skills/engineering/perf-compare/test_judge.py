import contextlib
import importlib.util
import io
import json
from pathlib import Path
import tempfile
import unittest


SPEC = importlib.util.spec_from_file_location('judge', Path(__file__).with_name('judge.py'))
judge = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(judge)

# 평균 11, worst 12, 표본 표준편차 약 0.816
BEFORE = [10, 11, 12, 10, 11, 12, 10, 11, 12, 11]


def data(lower_is_better=True, **conditions):
    return {'lower_is_better': lower_is_better,
            'conditions': {name: {'before': before, 'after': after} for name, (before, after) in conditions.items()}}


class JudgeTest(unittest.TestCase):
    def test_avg_gain_beyond_spread_passes_while_worst_is_unchanged(self):
        results, overall = judge.judge(data(target=(BEFORE, [9, 10, 11, 9, 10, 12, 9, 10, 11, 10]),
                                            other=(BEFORE, BEFORE)))

        self.assertEqual(results['target'].worst_gain, 0)
        self.assertEqual(results['target'].verdict, '개선')
        self.assertEqual(results['other'].verdict, '차이 없음')
        self.assertEqual(overall, '통과')

    def test_avg_gain_equal_to_spread_is_not_an_improvement(self):
        # 폭과 avg 차이가 십진수로 모두 0.1이다. float로 계산하면 차이가 폭보다 커 보였다.
        before = [12.45, 12.15, 12.45, 12.15] + [12.3] * 6

        results, overall = judge.judge(data(cpu=(before, [round(value - 0.1, 2) for value in before])))

        self.assertEqual(results['cpu'].spread, results['cpu'].avg_gain)
        self.assertEqual(results['cpu'].verdict, '차이 없음')
        self.assertEqual(overall, '개선 확인 안 됨')

    def test_fails_when_avg_gets_worse_by_any_amount(self):
        results, overall = judge.judge(data(target=(BEFORE, BEFORE[:-1] + [11.1])))

        self.assertEqual(results['target'].verdict, '실패')
        self.assertEqual(overall, '실패')

    def test_fails_when_worst_gets_worse_even_if_avg_improves(self):
        results, overall = judge.judge(data(target=(BEFORE, [9, 9, 12.01, 9, 9, 9, 9, 9, 9, 9])))

        self.assertGreater(results['target'].avg_gain, results['target'].spread)
        self.assertEqual(results['target'].verdict, '실패')
        self.assertEqual(overall, '실패')

    def test_regression_in_one_condition_fails_even_when_another_improves(self):
        results, overall = judge.judge(data(target=(BEFORE, [9, 10] * 5), other=(BEFORE, BEFORE[:-1] + [12.5])))

        self.assertEqual(results['other'].verdict, '실패')
        self.assertEqual(overall, '실패')

    def test_small_gain_within_spread_is_not_an_improvement(self):
        results, overall = judge.judge(data(target=(BEFORE, BEFORE[:-1] + [10.5])))

        self.assertEqual(results['target'].verdict, '차이 없음')
        self.assertEqual(overall, '개선 확인 안 됨')

    def test_worst_gain_between_spread_and_twice_spread_is_not_an_improvement(self):
        results, overall = judge.judge(data(target=(BEFORE, [10, 11, 11, 10, 11, 11, 10, 11, 11, 11])))

        self.assertGreater(results['target'].worst_gain, results['target'].spread)
        self.assertLess(results['target'].worst_gain, 2 * results['target'].spread)
        self.assertEqual(results['target'].verdict, '차이 없음')

    def test_worst_must_improve_beyond_twice_the_spread_when_higher_is_better(self):
        before = [50] + [60] * 9

        results, overall = judge.judge(data(False, fps=(before, [58] + [60] * 9)))

        self.assertEqual(results['fps'].before.worst, 50)
        self.assertGreater(results['fps'].worst_gain, 2 * results['fps'].spread)
        self.assertEqual(results['fps'].verdict, '개선')
        self.assertEqual(overall, '통과')

    def test_lower_worst_fails_when_higher_is_better_even_if_avg_improves(self):
        results, overall = judge.judge(data(False, fps=([50] + [60] * 9, [49] + [61] * 9)))

        self.assertEqual(results['fps'].verdict, '실패')
        self.assertEqual(overall, '실패')

    def test_equal_decimal_means_are_not_a_regression(self):
        # 두 자리 소수의 합이 같아도 float로 더하면 평균이 1e-14만큼 나빠지던 값이다.
        text = json.dumps(data(cpu=([61.38, 93.57, 50.87, 46.1, 91.52, 81.25, 95.55, 76.64, 99.96, 65.88],
                                    [61.38, 96.9, 50.87, 46.1, 91.52, 81.25, 95.55, 76.64, 99.96, 62.55])))

        results, overall = judge.judge(json.loads(text))

        self.assertEqual(results['cpu'].avg_gain, 0)
        self.assertEqual(results['cpu'].verdict, '차이 없음')

    def test_any_gain_counts_when_before_runs_do_not_vary(self):
        results, overall = judge.judge(data(frames=([4] * 10, [3] + [4] * 9)))

        self.assertEqual(results['frames'].spread, 0)
        self.assertEqual(results['frames'].verdict, '개선')

    def test_rejects_a_condition_without_exactly_ten_runs_each(self):
        with self.assertRaisesRegex(ValueError, '정확히 10회'):
            judge.judge(data(short=([1, 2], [1, 2])))
        with self.assertRaisesRegex(ValueError, '지금 11회'):
            judge.judge(data(long=(BEFORE + [11], BEFORE)))

    def test_rejects_direction_written_as_text(self):
        with self.assertRaisesRegex(ValueError, 'lower_is_better'):
            judge.judge(data('false', fps=(BEFORE, BEFORE)))

    def test_rejects_a_value_that_is_not_a_finite_number(self):
        with self.assertRaisesRegex(ValueError, '유한한 숫자'):
            judge.judge(data(cpu=(BEFORE, BEFORE[:-1] + [float('nan')])))

    def test_main_prints_the_overall_verdict_last(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'perf-compare.json'
            path.write_text(json.dumps(data(target=(BEFORE, BEFORE[:-1] + [11.1]))))
            output = io.StringIO()

            with contextlib.redirect_stdout(output):
                judge.main(str(path))

        lines = output.getvalue().splitlines()
        self.assertIn('| target |', lines[2])
        self.assertEqual(lines[-1], '판정: 실패')


if __name__ == '__main__':
    unittest.main()
