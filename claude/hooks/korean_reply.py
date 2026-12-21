"""Claude가 이번 턴에 쓴 글이 영어 위주면 종료를 막고 한국어로 다시 쓰게 한다."""

import json
import re
import sys


CODE = re.compile(r'```.*?```|`[^`\n]*`|https?://\S+|\]\([^)]*\)', re.S)
HANGUL = re.compile(r'[가-힣]')
LATIN_WORD = re.compile(r"^[A-Za-z][A-Za-z'’-]+$")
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
    hangul, latin = counts(text)
    if latin < MIN_LATIN_WORDS or hangul / (hangul + latin) >= MIN_HANGUL_SHARE:
        return None
    return {'decision': 'block', 'reason': (
        f'이번 턴의 답이 영어 위주입니다(한글 단어 {hangul}개, 영어 단어 {latin}개). '
        '사용자는 한국어로만 답하라고 했습니다. 같은 내용을 한국어로 다시 쓰세요. '
        '코드, 식별자, 명령과 원문 인용은 원래 표기로 둡니다.'
    )}


if __name__ == '__main__':
    result = handle(json.load(sys.stdin))
    if result:
        print(json.dumps(result, ensure_ascii=False))
