#!/usr/bin/env python3
"""Claude Code UserPromptSubmit hook: keep from the model a prompt in which keys the user typed joined what a helper
was typing into that session.

A helper marks the text it types into a session right before it types it (typing_into()). prompt_hook.sh starts this
only while a mark exists, with the marks folder as its argument, and Claude Code sends it the prompt it is about to
submit. A prompt equal to its session's mark, give or take surrounding whitespace, is the helper's own: it passes and
the mark goes. One that contains the mark but is not equal had the user's keys joined in: it is blocked once, and the
mark records so for the helper, which tries its input again later. Any other prompt is the user's and passes. Claude
Code 2.1.335-2.1.337 runs this hook only for a prompt it would send to the model, so a slash command that went
through as a command never comes here.
"""

import contextlib
import functools
import json
from pathlib import Path
import sys
import time

from storage import SwitcherError, read_json, write_json

MARKS = 'typing'  # under the state folder; prompt_hook.sh looks there too
# Longer than a helper types one input: up to DRAW_SECONDS for the draw, RETRY_SECONDS of refused Enter and
# HOOK_SECONDS for this hook's verdict (refresh.py). A mark left past it was left by a helper that ended meanwhile.
MARK_SECONDS = 60
# Shown above Claude Code's 「Original prompt: …」 line.
BLOCK_REASON = ('[계정 자동변환기] 자동으로 넣던 「{text}」에 직접 친 글자가 섞여 이 입력을 모델에 보내지 않았습니다. '
                '전환기가 자동 입력을 다시 넣습니다. 직접 친 글은 아래 Original prompt에서 다시 보내 주세요.')
PREVIEW_CHARS = 20


@contextlib.contextmanager
def typing_into(root, name, session_id, text):
    """Mark text as what a helper types into session_id while the block runs, MARK_SECONDS at most. The block gets a
    function telling what the hook made of it so far: 'passed', 'blocked' or None."""
    path = Path(root) / MARKS / f'{name}.json'
    path.parent.mkdir(mode=0o700, exist_ok=True)
    write_json(path, {'session_id': session_id, 'text': text, 'until': time.time() + MARK_SECONDS})
    try:
        yield functools.partial(verdict, path)
    finally:
        path.unlink(missing_ok=True)


def verdict(path):
    try:
        return 'blocked' if read_json(path).get('blocked') else None
    except FileNotFoundError:
        return 'passed'


def judge(marks, session_id, prompt):
    """The reason to block prompt with, or None to let it through."""
    for path in Path(marks).glob('*.json'):
        try:
            mark = read_json(path)
        except (FileNotFoundError, ValueError, SwitcherError):
            continue
        if (type(mark.get('until')) not in (int, float) or not isinstance(mark.get('session_id'), str)
                or not isinstance(mark.get('text'), str)):
            continue
        if mark['until'] < time.time():
            path.unlink(missing_ok=True)
            continue
        if mark['session_id'] != session_id or mark.get('blocked'):
            continue
        text = mark['text']
        if prompt.strip() == text.strip():
            path.unlink(missing_ok=True)
        elif text in prompt:
            write_json(path, dict(mark, blocked=True))
            shown = text if len(text) <= PREVIEW_CHARS else text[:PREVIEW_CHARS] + '…'
            return BLOCK_REASON.format(text=shown)
        return None
    return None


def main(marks):
    payload = json.load(sys.stdin)
    reason = judge(marks, payload['session_id'], payload['prompt'])
    if reason:
        json.dump({'decision': 'block', 'reason': reason}, sys.stdout, ensure_ascii=False)
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1]))
