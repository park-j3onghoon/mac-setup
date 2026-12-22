`~/.claude/` 아래 파일은 컨텍스트에 없거나 마지막으로 읽은 뒤 바뀌었을 때만 Read한다.

Codex에서는 작업 전에 `~/.claude/lib/codex.md`와 이 파일의 `@` 줄이 가리키는 파일을 Read하고 따른다.

@~/.claude/lib/work-style.md
@~/.claude/lib/answer-style.md
@~/.claude/instructions/company.md

수정이든 다른 작업이든 사용자가 하자고 하면 항상 `~/.claude/skills/grill/SKILL.md`를 먼저 수행한다. 기존 합의와 사실로 정해지는 부분은 그 근거를 확인하고, 사용자가 정할 선택은 한 번에 하나씩 묻는다.

코드를 설계하거나 작성하거나 리뷰할 때는 `~/.claude/lib/coding/index.md`를 Read하고 변경에 해당하는 규칙을 적용한다. 스킬과 서브에이전트에도 같은 기준을 전달한다.

도구, 서비스, 라이브러리나 기술스택을 고르거나 추가하거나 교체할 때는 `~/.claude/lib/work-style.md`의 도구와 기술 선택 절에 따라 종류를 줄이는 안부터 검토한다. 스킬과 서브에이전트에도 같은 기준을 전달한다.

구현 계획을 세우거나 수정할 때마다 `~/.claude/skills/plan-decisions/SKILL.md`를 Read하고 수행한다. 대화로 세우는 계획에도 적용한다. 계획을 생략하고 바로 구현하면 첫 변경 전에 수행한다. 구현 중 새 사용자 결정이 생기면 그 선택에 의존하는 변경 전에 다시 수행한다.

사용자가 "기억해"라고 한 지시를 코드에서 판별할 수 있으면 `~/.claude/lib/work-style.md` 코드 작업 절대로 검사로 만든다. 그 밖의 작업 방식 지시는 메모리 대신 그 일을 맡는 `~/.claude/skills/*/SKILL.md`나 저장소 `AGENTS.md`에 반영한다. 반영한 뒤 같은 내용의 메모리는 지운다.
