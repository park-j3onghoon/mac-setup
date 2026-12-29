"""mcp__trello__trelloWriteCard 훅: 댓글 첫 줄 맨 앞의 `YYYY-MM-DD HH:MM KST`를 그 댓글의 작성 시각에 맞춘다.

add_comment 는 PreToolUse 에서 바꾸지 않는다. auto mode 는 훅이 입력을 바꾼 호출을 막아 다시 보내게 하고,
다시 보낸 호출에서 훅이 낸 updatedInput 은 버려서 작성 시각을 보장하지 못한다.
"""

from datetime import datetime, timedelta, timezone
import json
import re
import sys

from trello_inputs import check_input

KST = timezone(timedelta(hours=9))
LEADING_STAMP = re.compile(r'\A\d{4}-\d{2}-\d{2} \d{2}:\d{2} KST')
# Trello action id(24자리 16진수)의 앞 8자리는 작성 시각의 Unix 초다. 도구 입력은 ARI, 응답은 id 만 준다.
ACTION_ID = re.compile(r'(?:\A|/)([0-9a-f]{24})\Z')


def handle(payload):
    if payload['hook_event_name'] == 'PreToolUse':
        arguments = payload['tool_input']
        return check_input('mcp__trello__trelloWriteCard', arguments) or stamp_updated_comment(arguments)
    return check_added_comment(payload['tool_input'], payload['tool_response'])


def stamp_updated_comment(tool_input):
    if tool_input['action'] != 'update_comment':
        return None
    found = ACTION_ID.search(tool_input['commentId'])
    if found is None:
        return None
    stamp = to_kst_stamp(found[1])
    text = LEADING_STAMP.sub(stamp, tool_input['text'])
    if text == tool_input['text']:
        return None
    return {'hookSpecificOutput': {
        'hookEventName': 'PreToolUse',
        'updatedInput': {**tool_input, 'text': text},
        'additionalContext': f'훅이 Trello 댓글 첫 줄 시각을 그 댓글의 작성 시각 {stamp}로 바꿨다.',
    }}


def check_added_comment(tool_input, tool_response):
    if tool_input['action'] != 'add_comment':
        return None
    leading = LEADING_STAMP.match(tool_input['text'])
    if leading is None:
        return None
    found = ACTION_ID.search(find_comment_id(tool_response))
    if found is None:
        raise ValueError('add_comment response has no commentId ending in a 24-hex Trello action id; '
                         'update find_comment_id for the new response shape')
    stamp = to_kst_stamp(found[1])
    if leading[0] == stamp:
        return None
    return {'decision': 'block', 'reason': (
        f'Trello 댓글은 저장됐지만 첫 줄 시각 {leading[0]}이 Trello에 기록된 작성 시각 {stamp}와 다르다. '
        f'mcp__trello__trelloWriteCard 를 action "update_comment", cardId "{tool_input["cardId"]}", '
        f'commentId "ari:cloud:trello::action/{found[1]}", '
        f'방금 보낸 text 에서 첫 줄 맨 앞 시각만 {stamp}로 바꾼 text 로 불러 고쳐라.')}


def find_comment_id(value):
    # MCP 도구의 PostToolUse tool_response 꼴은 문서에 없어 JSON 글, content block 배열 같은 감싼 모양에 기대지 않고 찾는다.
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return ''
    if isinstance(value, dict):
        if 'commentId' in value:
            return value['commentId']
        value = list(value.values())
    if not isinstance(value, list):
        return ''
    return next(filter(None, map(find_comment_id, value)), '')


def to_kst_stamp(action_id):
    return datetime.fromtimestamp(int(action_id[:8], 16), KST).strftime('%Y-%m-%d %H:%M KST')


if __name__ == '__main__':
    output = handle(json.load(sys.stdin))
    if output:
        json.dump(output, sys.stdout, ensure_ascii=False)
