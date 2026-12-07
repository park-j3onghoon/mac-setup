`~/.claude/` 아래 파일은 컨텍스트에 없을 때만 Read한다. 세션 중에 바뀐 파일은 다시 Read한다.

Codex에서는 작업 전에 `~/.claude/lib/codex.md`와 이 파일의 `@` 줄이 가리키는 파일을 Read하고 따른다.

@~/.claude/lib/work-style.md
@~/.claude/lib/answer-style.md
@~/.claude/instructions/company.md

수정이든 다른 작업이든 사용자가 하자고 하면 항상 `~/.claude/skills/grill/SKILL.md`를 먼저 수행한다. 기존 합의와 사실로 정해지는 부분은 그 근거를 확인하고, 사용자가 정할 선택은 한 번에 하나씩 묻는다.

답변이나 초안을 보내거나 문서를 저장하기 직전에 도메인 용어를 원문과 대조한다. 번역하거나 음차한 곳은 `~/.claude/lib/answer-style.md`의 상대방이 쓰는 용어를 따른다 절에 맞춰 고친다.

구현 계획을 세우거나 수정할 때마다 `~/.claude/skills/plan-decisions/SKILL.md`를 Read하고 수행한다. 대화로 세우는 계획에도 적용한다. 계획을 생략하고 바로 구현하면 첫 변경 전에 수행한다. 구현 중 새 사용자 결정이 생기면 그 선택에 의존하는 변경 전에 다시 수행한다.
