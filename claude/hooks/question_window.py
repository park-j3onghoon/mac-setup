"""질문 창 하나에 질문 하나만 넣게 한다. 사용자가 한 번에 받겠다고 했으면 그 뒤 사용자의 다음 말까지 여러 개를 허용한다.
추천이 붙은 결정 질문은 찾아본 지난 말씀과 그것으로 정할 수 없는 까닭이 있어야 연다."""

import json
import re
import sys


HOW_TO_ASK = '묻는 방식'
ALL_AT_ONCE = re.compile(r'한\s?번에|한꺼번에|몰아서')
ONE_AT_A_TIME = re.compile(r'하나씩|한 개씩')
RECOMMENDED = re.compile(r'recommended|추천', re.IGNORECASE)
GROUNDS = ('찾아본 지난 말씀', '정할 수 없는 까닭')
NO_GROUNDS = (
    '결정을 묻기 전에 결정 기록, 정책 파일과 지난 대화에서 사용자의 말을 찾으세요. 찾은 말이나 '
    '`~/.claude/lib/work-style.md`의 묻는 것과 정하는 것 절로 정해지면 묻지 않고 정한 뒤 결과를 알립니다. 그래도 물어야 하면 '
    f'질문에 `{GROUNDS[0]}: ...`과 `{GROUNDS[1]}: ...`을 한 줄씩 적어 다시 여세요. 질문: {{headers}}'
)
REASON = (
    '질문 창 하나에는 질문 하나만 넣습니다(지금 {count}개). 질문 하나에 지금 화면이나 동작, 선택지마다 달라지는 실제 사례, '
    f'추천과 이유를 자세히 적어 다시 물으세요. 결정이 셋 이상 남았으면 먼저 header가 `{HOW_TO_ASK}`인 질문 하나로 '
    '무엇이 몇 개 남았는지 알리고 `하나씩`과 `한 번에` 가운데 고르게 하세요. 사용자가 `한 번에`를 고르면 여러 개를 넣을 수 있습니다.'
)


def handle(payload):
    questions = payload['tool_input'].get('questions')
    if not isinstance(questions, list):
        return None
    if len(questions) > 1 and not wants_all_at_once(payload['transcript_path']):
        return deny(REASON.format(count=len(questions)))
    groundless = [question.get('header', '') for question in questions if lacks_grounds(question)]
    return deny(NO_GROUNDS.format(headers=', '.join(groundless))) if groundless else None


def deny(reason):
    return {'hookSpecificOutput': {
        'hookEventName': 'PreToolUse',
        'permissionDecision': 'deny',
        'permissionDecisionReason': reason,
    }}


def lacks_grounds(question):
    """추천이 붙은 결정 질문인데 근거 두 줄 가운데 빠지거나 빈 것이 있는지다. 묻는 방식 질문은 결정이 아니라 뺀다."""
    labels = [option.get('label', '') for option in question.get('options') or []]
    if question.get('header') == HOW_TO_ASK or not any(map(RECOMMENDED.search, labels)):
        return False
    return not all(re.search(rf'{ground}[*_`]*[ \t]*[:：][*_`]*[ \t]*\S', question.get('question', '')) for ground in GROUNDS)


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
