#!/usr/bin/env python3
"""이전 버전과 개선 버전을 조건마다 10회씩 잰 값으로 성능 개선을 판정한다.

입력 JSON: {"lower_is_better": true, "conditions": {"{조건}": {"before": [10개], "after": [10개]}}}
폭은 이전 버전 10회의 표본 표준편차다. avg나 worst가 조금이라도 나빠지면 실패, 아니면
avg가 폭보다 크게 또는 worst가 폭의 2배보다 크게 좋아졌을 때 개선이다. 실패한 조건이 있으면
실패, 없고 개선한 조건이 하나 이상이면 통과, 그 밖에는 개선 확인 안 됨이다. best는 기록만 한다.
값은 JSON에 적힌 십진수 그대로 계산한다.
"""

import json
import math
import statistics
import sys
from dataclasses import dataclass
from decimal import Decimal
from typing import NamedTuple

RUNS = 10


class Summary(NamedTuple):
    worst: Decimal
    best: Decimal
    avg: Decimal


@dataclass(frozen=True)
class ConditionResult:
    before: Summary
    after: Summary
    spread: Decimal
    avg_gain: Decimal
    worst_gain: Decimal
    verdict: str


def measured(name: str, side: str, values: list) -> list[Decimal]:
    if len(values) != RUNS:
        raise ValueError(f'{name} {side}: 정확히 {RUNS}회 값이 필요하다(지금 {len(values)}회). '
                         'perf-compare.md의 회차 기록과 대조해 모자란 회차는 같은 조건으로 더 재고, '
                         '넘치면 값이 나오지 않아 다시 잰 회차가 섞였는지 본다. 값을 보고 회차를 고르지 않는다.')
    if any(isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value)
           for value in values):
        raise ValueError(f'{name} {side}: 값은 유한한 숫자로만 쓴다. 측정 출력의 숫자를 그대로 옮긴다.')
    # float의 이진 오차로 십진수로는 같은 평균이 나빠짐으로 판정되지 않게 적힌 십진수로 바꿔 계산한다.
    return [Decimal(str(value)) for value in values]


def summarize(values: list[Decimal], lower_is_better: bool) -> Summary:
    worst, best = (max, min) if lower_is_better else (min, max)
    return Summary(worst(values), best(values), statistics.mean(values))


def judge_condition(before: list[Decimal], after: list[Decimal], lower_is_better: bool) -> ConditionResult:
    sign = 1 if lower_is_better else -1
    previous = summarize(before, lower_is_better)
    current = summarize(after, lower_is_better)
    spread = statistics.stdev(before)
    avg_gain = sign * (previous.avg - current.avg)
    worst_gain = sign * (previous.worst - current.worst)
    if avg_gain < 0 or worst_gain < 0:
        verdict = '실패'
    elif avg_gain > spread or worst_gain > 2 * spread:
        verdict = '개선'
    else:
        verdict = '차이 없음'
    return ConditionResult(previous, current, spread, avg_gain, worst_gain, verdict)


def judge(data: dict) -> tuple[dict[str, ConditionResult], str]:
    if not isinstance(data.get('lower_is_better'), bool):
        raise ValueError('lower_is_better는 true나 false로 쓴다. 지표가 낮을수록 좋으면 true다.')
    if not data.get('conditions'):
        raise ValueError('conditions에 조건을 하나 이상 넣는다.')
    results = {}
    for name, runs in data['conditions'].items():
        results[name] = judge_condition(measured(name, 'before', runs.get('before', [])),
                                        measured(name, 'after', runs.get('after', [])), data['lower_is_better'])
    verdicts = {result.verdict for result in results.values()}
    if '실패' in verdicts:
        overall = '실패'
    elif '개선' in verdicts:
        overall = '통과'
    else:
        overall = '개선 확인 안 됨'
    return results, overall


def triple(summary: Summary) -> str:
    return ' / '.join(f'{value:.2f}' for value in summary)


def main(path: str) -> None:
    with open(path) as file:
        results, overall = judge(json.load(file))
    print('| 조건 | 이전 worst / best / avg | 개선 worst / best / avg | 폭 | avg 차이 | worst 차이 | 판정 |')
    print('|---|---|---|---:|---:|---:|---|')
    for name, result in results.items():
        print(f'| {name} | {triple(result.before)} | {triple(result.after)} | {result.spread:.2f} '
              f'| {result.avg_gain:+f} | {result.worst_gain:+f} | {result.verdict} |')
    print('판정:', overall)


if __name__ == '__main__':
    main(sys.argv[1])
