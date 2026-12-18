---
name: push-commit
description: 사용자가 push를 요청할 때 변경을 커밋하고 브랜치를 push한 뒤, PR이 있으면 제목·본문을 코드에 맞춘다. 사람 리뷰를 받기 전이면 Claude가 push하고, 받은 뒤면 사용자가 push한다. push 요청이 없는 로컬 커밋에는 쓰지 않는다.
model: sonnet
effort: low
---

`~/.claude/lib/skill-agents.md`를 Read하고 `skill-low`로 수행한다. 변경이 섞여 이번 커밋에 포함할 범위를 골라야 하면 `skill-medium`이 diff와 대상 파일을 확정한 뒤 이 역할에 넘긴다.

1. `~/.claude/lib/push.md`를 Read하고 첫머리의 명령으로 대상을 정한다. → 완료: 작업 디렉토리, 브랜치, 레포와 PR 유무가 확인됐다.
2. 미커밋 변경이 있으면 `~/.claude/lib/pr-rules.md`를 Read하고 커밋한다. → 완료: 이번 변경이 커밋됐거나 사용자가 제외했다.
3. `~/.claude/lib/push.md`의 push 절을 마친 뒤 PR 갱신 절을 수행한다. → 완료: push한 커밋 범위와 PR URL 또는 PR이 없다는 사실을 전달했다.
