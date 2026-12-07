#!/usr/bin/env python3
"""Codex PermissionRequest 훅 입력을 대화의 승인 검토자가 auto_review가 아닐 때만 인자로 받은 cmux 훅 명령에 넘긴다.

Codex 0.174.0은 자동 검토가 사람 대신 판단할 요청에도 이 훅을 먼저 부르고, 훅 입력에는 검토자가 없다. 검토자는 대화
기록(transcript_path)의 turn_context마다 approvals_reviewer로 남는다. 검토자를 모르면 지금처럼 cmux에 넘긴다.
"""

import json
import subprocess
import sys


def main(cmux_hook):
    payload = sys.stdin.buffer.read()
    transcript = json.loads(payload)['transcript_path']
    if transcript and approvals_reviewer(transcript) == 'auto_review':
        print('{}')
        return 0
    return subprocess.run(cmux_hook, input=payload).returncode


def approvals_reviewer(transcript):
    reviewer = None
    try:
        with open(transcript, 'rb') as stream:
            for line in stream:
                if b'"turn_context"' not in line:
                    continue
                try:
                    event = json.loads(line)
                except ValueError:  # Codex가 아직 쓰는 중인 마지막 줄
                    continue
                if event.get('type') == 'turn_context':
                    reviewer = event['payload'].get('approvals_reviewer')
    except OSError:
        return None
    return reviewer


if __name__ == '__main__':
    raise SystemExit(main(sys.argv[1:]))
