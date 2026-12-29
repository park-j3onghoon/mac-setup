"""Claude Code가 백그라운드 작업의 완료 알림을 기다리도록 한다."""

import json
import re
import sys


DELAY = re.compile(r'^\s*(?:/bin/)?sleep\s+(\d+(?:\.\d+)?)([smh]?)[ \t]*(?:;|&&|\n)\s*')
TASK_PATH = re.compile(r'/tmp/claude-\d+/(?:[^/\s]+/){1,2}(?:scratchpad|tasks)(?:/|\s|$)')
CHECK = re.compile(
    r'(?:(?:cd\s+\S+\s*&&|\w+=/\S+;|date;|sleep 0;)\s*)?'
    r'(?:cat|tail|head|grep|rg|wc|cut|sed|ls|date|for)(?:\s|;|$)'
)
PULL_REQUEST = re.compile(r'(?:cd\s+\S+\s*(?:&&|;)\s*)?gh\s+(?:pr|run)\s+(?:view|checks|list)\b')
LONG_DELAY_SECONDS = 20
SECONDS = {'': 1, 's': 1, 'm': 60, 'h': 3600}
TIMER = re.compile(r"echo (?:waited|done)|date(?: '\+%H:%M(?::%S)?')?")


def handle(payload):
    tool = payload['tool_input']
    if tool.get('run_in_background'):
        return None
    command = tool.get('command', '')
    delay = DELAY.match(command)
    if not delay:
        return None
    check = command[delay.end():].strip()
    reads_task = CHECK.match(check) and TASK_PATH.search(check)
    waits_for_pull_request = (float(delay[1]) * SECONDS[delay[2]] >= LONG_DELAY_SECONDS
                              and PULL_REQUEST.match(check))
    if not reads_task and not waits_for_pull_request and not TIMER.fullmatch(check):
        return None
    return {'hookSpecificOutput': {
        'hookEventName': 'PreToolUse',
        'permissionDecision': 'deny',
        'permissionDecisionReason': (
            'sleep 뒤에 작업 상태를 확인하는 명령입니다. 같은 확인을 재시도하지 마세요. '
            '담당자나 백그라운드 명령의 완료 알림을 기다리고 알림이 오면 결과를 한 번 읽으세요. '
            '알림이 없으면 종료 조건과 기한을 둔 백그라운드 명령 하나로 기다리세요.'
        ),
    }}


if __name__ == '__main__':
    result = handle(json.load(sys.stdin))
    if result:
        print(json.dumps(result, ensure_ascii=False))
