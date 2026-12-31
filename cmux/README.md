# cmux 세션 이름

Claude Code와 Codex는 `claude/lib/plans-path.md`에 따라 주 작업의 Linear 제목과 짧은 작업명을 정한다. 직접 쓰는 zsh는 폴더와 Git 브랜치를 기본으로 표시한다. 고정할 이름은 해당 탭에서 지정한다.

```sh
cmux-session '표 검토' --card '월간 보고서 작성'
cmux-session '개발 환경 정리'
cmux-session --html ~/plans/example/notes/report.html
```

첫 명령은 다른 터미널에 같은 이름이 있으면 `월간 보고서 작성 - 표 검토`를 쓴다. 작업명까지 같으면 ` (2)`부터 붙인다. 두 번째 명령은 카드가 없는 경우다. 마지막 명령은 UTF-8 HTML의 첫 줄에 현재 워크스페이스와 탭의 실제 이름을, 브라우저 탭 제목에 탭 이름을 붙인다. 이 명령은 파일을 열지 않는다.

# cmux notification policy

`notification-filter.py` is registered as a global notification hook in
`~/.config/cmux/cmux.json`. It suppresses completion effects when cmux reports
`agent.pending=true` or `agent.isSubagent=true`, and preserves the final parent
completion and requests that require a human decision.
Final completions keep their banner/history, but do not mark the surface as
requiring input. This prevents a previous completion from showing `Needs input`
while the next request is running.

cmux 0.64.22 does not pass `agent` metadata. For Codex, the hook resolves the
surface's user session by its exact rollout filename and first session metadata,
then scans backwards for the last top-level turn event. It ignores child/fork
metadata and corrupted registry transcript paths. Unknown or active turns stay
silent; terminal events are retried briefly to allow the JSONL append to flush.

`codex-permission-filter.py` keeps every Codex approval request in a
conversation whose reviewer is `auto_review` from showing `Needs input`. cmux
0.64.22 marks every Codex `PermissionRequest` hook as needing input, and Codex
0.174.0 runs that hook before its `auto_review` reviewer decides without asking
anyone. The Codex launcher (`codex/account-switcher/launcher.py`) puts this
filter in front of the hook command that the cmux `codex` wrapper adds, and runs
the cmux hook directly when the filter file cannot be read. The filter reads the
last `turn_context.approvals_reviewer` in the hook's `transcript_path` and runs
the cmux hook unless it is `auto_review`; an unknown reviewer reaches cmux. A
request that the `auto_review` reviewer leaves to a person shows only Codex's
own notification.

The study room also removes cmux targeting variables from its background CLI
environment and opts out of wrapper hooks, so grading is not reported as a
separate terminal conversation.

Reference: https://github.com/manaflow-ai/cmux/blob/main/docs/notifications.md#agent-event-context
