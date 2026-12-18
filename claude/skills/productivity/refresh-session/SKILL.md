---
name: refresh-session
description: 사용자가 새 세션에서 이어 가자고 할 때, 다음 작업을 새 프로세스의 빈 컨텍스트에서 잇는다. Claude Code·Codex 둘 다 지금 세션을 끄고 같은 cmux 탭에서 다시 띄우거나(Claude Code는 설치된 최신 버전으로) 새 탭 명령을 만든다. 지금 세션에서 이어 하는 작업에는 쓰지 않는다.
argument-hint: "[--tab] [--model 모델] [--effort 레벨] [/스킬 인자 | 할 일]"
allowed-tools:
  - Bash(bash ${CLAUDE_SKILL_DIR}/restart.sh *)
---

인자에서 `--tab`·`--model`·`--effort`를 떼고 남은 글을 첫 프롬프트로 쓴다. 남은 글이 없으면 이 대화에서 마지막으로 안내한 다음 단계를 쓰고, 그것도 없으면 AskUserQuestion으로 무엇을 실행할지 묻는다.

`--tab`이 있으면 새 탭, 없으면 재시작을 선택한다. 명령 인자로 넘길 {첫 프롬프트} 안의 `'`는 `'\''`로 바꾼다.

Codex에서는 `~/.claude/skills/refresh-session/codex.md`를 Read해 실행하고, Claude Code에서는 아래 두 단계를 수행한다. 실행 결과는 두 환경 모두 결과 표시 절을 따른다.

## 1. 값 확정

- 첫 프롬프트에 넣는 슬래시 명령은 하나로 제한한다.
- 첫 프롬프트가 슬래시 명령이 아니면, 다음 작업에 쓰는 파일의 절대경로를 넣는다. 그 파일만으로 알 수 없는 합의나 진행 상태는 대화에서 확인해 프롬프트에 함께 적는다.
- 모델: `--model` 값, 없으면 이 세션 모델의 별칭(`opus`·`sonnet`·`haiku`·`fable`)을 쓴다.
- effort: `--effort` 값, 없으면 `${CLAUDE_EFFORT}`를 쓴다.
- 권한 모드: 이 세션이 auto 모드면 `auto`, 아니면 `manual`을 쓴다.
- 에이전트 명령: `claude --model {모델} --effort {effort} --permission-mode {권한 모드}`.
- 디렉토리: 항상 `${CLAUDE_PROJECT_DIR}`를 쓴다.

→ 완료: 모드, 첫 프롬프트, 에이전트 명령, 디렉토리가 정해졌다.

## 2. 실행

선택한 모드의 명령 하나를 Bash로 한 번 실행한다. 새 탭이면 현재 세션을 열어 둔다.

```bash
# 새 탭
bash ${CLAUDE_SKILL_DIR}/restart.sh tab '{디렉토리}' '{에이전트 명령}' '{첫 프롬프트}'
# 재시작
bash ${CLAUDE_SKILL_DIR}/restart.sh restart '{디렉토리}' "$PPID" '{에이전트 명령}' '{첫 프롬프트}'
```

## 결과 표시

- 종료 코드가 0이면 새 탭은 클립보드에 복사된 명령을 bash 코드 블록 한 줄로 보이고 그 아래 "클립보드에 복사했습니다." 한 줄만 쓴다. 재시작은 스크립트가 출력한 줄만 그대로 보인다.
- 실패하면 에러 메시지를 한 줄로 쓴다. 재시작 명령을 다시 실행하지 않는다.

→ 완료: 스크립트가 성공했고 선택한 모드의 결과가 표시됐다.
