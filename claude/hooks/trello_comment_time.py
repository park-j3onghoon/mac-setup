"""PreToolUse(mcp__trello__trelloWriteCard): 댓글 첫 줄 맨 앞의 `YYYY-MM-DD HH:MM KST`를 실제 시각으로 바꿔 넣는다.

add_comment 는 지금 시각, update_comment 는 고쳐도 작성 시각이 그대로 남도록 그 댓글의 작성 시각을 쓴다.
막고 다시 쓰게 하지 않는 것은 긴 댓글을 다시 만드는 사이에 분이 또 넘어가기 때문이다.
"""

from datetime import datetime, timedelta, timezone
import json
import re
import sys

KST = timezone(timedelta(hours=9))
LEADING_STAMP = re.compile(r'\A\d{4}-\d{2}-\d{2} \d{2}:\d{2} KST')
# Trello action id(24자리 16진수)의 앞 8자리는 생성 시각의 Unix 초다.
COMMENT_CREATED_SECONDS = re.compile(r'action/([0-9a-f]{8})[0-9a-f]{16}\Z')


def hook_output(payload, now):
    tool_input = payload['tool_input']
    written_at = comment_time(tool_input, now)
    if written_at is None:
        return None
    stamp = written_at.astimezone(KST).strftime('%Y-%m-%d %H:%M KST')
    text, replaced = LEADING_STAMP.subn(stamp, tool_input['text'])
    if not replaced:
        return None
    return {'hookSpecificOutput': {
        'hookEventName': 'PreToolUse',
        'updatedInput': {**tool_input, 'text': text},
        'additionalContext': f'훅이 Trello 댓글 첫 줄 시각을 {stamp}로 맞췄다.',
    }}


def comment_time(tool_input, now):
    action = tool_input['action']
    if action == 'add_comment':
        return now
    if action != 'update_comment':
        return None
    created = COMMENT_CREATED_SECONDS.search(tool_input['commentId'])
    if created is None:
        return None
    return datetime.fromtimestamp(int(created[1], 16), KST)


if __name__ == '__main__':
    output = hook_output(json.load(sys.stdin), datetime.now(KST))
    if output:
        json.dump(output, sys.stdout, ensure_ascii=False)
