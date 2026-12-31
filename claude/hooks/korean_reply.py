"""Claude가 이번 턴에 쓴 글이 영어 위주이거나 묻는지 정했는지 알 수 없거나 낫표를 쓰면 종료를 막고 다시 쓰게 한다."""

import json
import re
import sys


CODE = re.compile(r'```.*?```|`[^`\n]*`|https?://\S+|\]\([^)]*\)', re.S)
HANGUL = re.compile(r'[가-힣]')
LATIN_WORD = re.compile(r"^[A-Za-z][A-Za-z'’-]+$")
VAGUE_ASK = re.compile(r'[^\n.?!]*원하(?:시면|신다면|면)[^\n.?!]*(?:말씀|알려|답)[^\n.?!]*주(?:세요|시면|십시오)')
CORNER_BRACKET = re.compile(r'[「」『』【】〈〉《》]')
MIN_LATIN_WORDS = 12
MIN_HANGUL_SHARE = 0.3


def counts(text):
    hangul = latin = 0
    for token in CODE.sub(' ', text).split():
        if HANGUL.search(token):
            hangul += 1
        elif LATIN_WORD.match(token.strip('*_#>()[]{}:;,.!?"“”')):
            latin += 1
    return hangul, latin


def prompt_boundary(entry):
    if entry.get('type') != 'user':
        return False
    content = entry.get('message', {}).get('content')
    if isinstance(content, str):
        return True
    return any(block.get('type') == 'text' for block in content or [])


def turn_text(lines):
    texts = []
    for line in reversed(lines):
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if prompt_boundary(entry):
            break
        if entry.get('type') == 'assistant':
            for block in entry.get('message', {}).get('content') or []:
                if block.get('type') == 'text':
                    texts.append(block['text'])
    return '\n'.join(reversed(texts))


def handle(payload, read=lambda path: open(path, encoding='utf-8').read().splitlines()):
    if payload.get('stop_hook_active'):
        return None
    text = turn_text(read(payload['transcript_path']))
    reason = english_reason(text) or vague_ask_reason(text) or corner_bracket_reason(text)
    return reason and {'decision': 'block', 'reason': reason}


def english_reason(text):
    hangul, latin = counts(text)
    if latin < MIN_LATIN_WORDS or hangul / (hangul + latin) >= MIN_HANGUL_SHARE:
        return None
    return (
        f'이번 턴의 답이 영어 위주입니다(한글 단어 {hangul}개, 영어 단어 {latin}개). '
        '사용자는 한국어로만 답하라고 했습니다. 같은 내용을 한국어로 다시 쓰세요. '
        '코드, 식별자, 명령과 원문 인용은 원래 표기로 둡니다.'
    )


def vague_ask_reason(text):
    found = VAGUE_ASK.search(CODE.sub(' ', text))
    return found and (
        f'묻는 것인지 정한 것인지 알 수 없는 문장이 있습니다: "{found[0].strip()}". '
        '답에 따라 할 일이 달라지면 질문 창이나 답의 마지막 문단에서 고를 것을 짚어 질문으로 물으세요. '
        '물을 일이 아니면 정한 것과 이유만 적고 이 문장을 빼세요.'
    )


def corner_bracket_reason(text):
    found = CORNER_BRACKET.search(CODE.sub(' ', text))
    return found and (
        f'답에 입력하기 번거로운 괄호 기호 {found[0]} 가 있습니다. '
        '화면 문구와 이름은 기호 없이, 직접 인용은 큰따옴표로 다시 쓰세요. 코드 안의 글자는 그대로 둡니다.'
    )


if __name__ == '__main__':
    result = handle(json.load(sys.stdin))
    if result:
        print(json.dumps(result, ensure_ascii=False))
