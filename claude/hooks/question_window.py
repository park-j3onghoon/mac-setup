"""질문 창 하나에 질문 하나만 넣게 한다. 사용자가 한 번에 받겠다고 했으면 그 뒤 사용자의 다음 말까지 여러 개를 허용한다."""

import json
import re
import sys


HOW_TO_ASK = '묻는 방식'
ALL_AT_ONCE = re.compile(r'한\s?번에|한꺼번에|몰아서')
ONE_AT_A_TIME = re.compile(r'하나씩|한 개씩')
REASON = (
    '질문 창 하나에는 질문 하나만 넣습니다(지금 {count}개). 질문 하나에 지금 화면이나 동작, 선택지마다 달라지는 실제 사례, '
    f'추천과 이유를 자세히 적어 다시 물으세요. 결정이 셋 이상 남았으면 먼저 header가 `{HOW_TO_ASK}`인 질문 하나로 '
    '무엇이 몇 개 남았는지 알리고 `하나씩`과 `한 번에` 가운데 고르게 하세요. 사용자가 `한 번에`를 고르면 여러 개를 넣을 수 있습니다.'
)


def handle(payload):
    questions = payload['tool_input'].get('questions')
    if not isinstance(questions, list) or len(questions) < 2 or wants_all_at_once(payload['transcript_path']):
        return None
    return {'hookSpecificOutput': {
        'hookEventName': 'PreToolUse',
        'permissionDecision': 'deny',
        'permissionDecisionReason': REASON.format(count=len(questions)),
    }}


def wants_all_at_once(transcript_path):
    agreed = False
    with open(transcript_path, encoding='utf-8') as transcript:
        for line in transcript:
            if '"human"' in line or '"answers"' in line:
                for text in user_words(json.loads(line)):
                    agreed = bool(ALL_AT_ONCE.search(text)) and not ONE_AT_A_TIME.search(text)
    return agreed


def user_words(row):
    """사용자가 직접 쓴 말과 묻는 방식 질문의 답만 고른다."""
    result = row.get('toolUseResult')
    if isinstance(result, dict) and 'answers' in result:
        return [result['answers'].get(question['question'], '') for question in result['questions']
                if question['header'] == HOW_TO_ASK]
    attachment = row.get('attachment') or {}
    if (row.get('origin') or attachment.get('origin') or {}).get('kind') != 'human':
        return []
    content = attachment.get('prompt') or (row.get('message') or {}).get('content')
    if isinstance(content, str):
        return [content]
    return [' '.join(block.get('text', '') for block in content or [] if block.get('type') == 'text')]


if __name__ == '__main__':
    result = handle(json.load(sys.stdin))
    if result:
        print(json.dumps(result, ensure_ascii=False))
