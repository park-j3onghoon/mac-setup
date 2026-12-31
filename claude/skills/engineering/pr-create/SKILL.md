---
name: pr-create
description: 새 PR을 Draft로 만들거나 기존 PR에 AI 리뷰를 요청할 때 쓴다. 기본으로 CodeRabbit을 포함한 AI 리뷰어 4개에 요청하고 지적에 대응한다. 기존 PR의 리뷰 답글만 요청받으면 사용자 말투로 초안을 보여 준다. PR 없이 push만 하는 요청과 다른 사람의 PR 리뷰에는 쓰지 않는다.
model: sonnet
effort: medium
---

`~/.claude/lib/skill-agents.md`를 Read하고 `skill-medium`으로 수행한다. 문안과 대상이 확정되어 게시할 때부터 리뷰 요청과 기다리기까지는 `skill-low`가 맡는다. 리뷰 대응 절은 지적 확인, 코드와 테스트 수정, 검증, 답글까지 `skill-xhigh`가 맡는다. 기존 PR에서 해당 절로 바로 들어와도 같은 역할을 쓴다.

기존 PR의 리뷰 답글을 쓰거나 다듬는 요청이면 `~/.claude/lib/comment-tone.md`를 Read하고 원문과 확인한 근거에 맞춰 코멘트별 답글을 쓴다. 초안을 대화에 보여 주고 여기서 마친다.

## 1. 대상 확정

기존 PR의 AI 리뷰 요청이면 `gh pr view`로 열린 PR의 주소, 저장소, 브랜치와 head 커밋을 확인하고 2단계로 간다. 리뷰 대응 전에는 작업 디렉토리의 HEAD가 리뷰한 커밋과 일치하는지 확인한다.

`~/.claude/lib/push.md`를 Read하고 그 문서 첫머리대로 대상을 정하되, `status`를 보기 전에 `git -C {작업 디렉토리} fetch origin --quiet`로 원격을 받는다. base는 레포 기본 브랜치(`gh repo view --json defaultBranchRef -q .defaultBranchRef.name`)로 하고, stacked PR이면 직전 스택 브랜치, 사용자가 지정했으면 그 값으로 한다. `~/.claude/lib/pr-rules.md`를 Read한다. 본문 구조와 제목·본문 언어는 그 문서를 따른다.

- 미커밋 변경이 있거나, 브랜치가 origin에 없거나 origin보다 앞서 있으면 `/push-commit`으로 먼저 올리라고 권하고 멈춘다.
- 이 브랜치의 PR이 이미 있으면 URL을 알리고, 제목·본문 갱신은 `/push-commit`으로 하라고 권하고 멈춘다.

→ 완료: 작업 디렉토리 절대경로, 브랜치, base, `{owner}/{repo}`가 정해졌고, 브랜치가 origin과 같으며, 이 브랜치의 PR이 없다.

## 2. 받을 리뷰 정하기

`~/.claude/lib/review-bots/index.md`를 Read하고 레포별 구성 절로 리뷰어를 정한다. 목록 파일이 없으면 CodeRabbit 외에 요청할 봇과 호출 경로를 사용자에게 묻는다. 기존 PR이면 3단계를 건너뛴다.

→ 완료: 같은 head에 이미 요청한 리뷰어와 새로 요청할 리뷰어를 합쳐 기본 4개 또는 사용자가 지정한 수와 일치한다.

## 3. PR 생성

제목은 `<type>: [<Linear ID>] <설명>`으로 쓴다. type은 Conventional Commits이고 scope는 생략한다(예: `fix: [ABC-123] 알림 메일 중복 발송 방어`). Linear ID는 브랜치명·커밋 메시지나 Linear API에서 찾고, 못 찾으면 사용자에게 묻는다. "없음"이면 대괄호를 뺀다.

제목·본문 초안을 보여 주며, 구분 줄 위에 넣을 글로 코드만으로 알기 어려운 작업 의도와 장기 설계 관점을 써 달라고 한다. 사용자가 글을 나중에 쓰기로 하면 본문을 구분 줄부터 쓴다. 승인받은 뒤 `gh pr create --draft --assignee @me --base {base}`로 만든다. reviewer는 비워 두고 사용자가 직접 지정한다.

만든 직후 과정 맥락을 코멘트로 단다(`gh pr comment {번호} --body …`). 남길 맥락이 없는 단발성 PR이면 생략한다.

1. 전체 진행 체크박스 목록: 이번 PR 몫은 `[x]`, 멀티-PR 안에서 이 PR의 위치. 각 항목은 작업 이름으로 쓴다.
2. 후속 작업(다음 PR들).
3. 설계 결정과 대안·근거.

→ 완료: 구분 줄 위에 넣을 글을 받았거나 사용자가 나중에 쓰기로 했고, PR URL을 사용자에게 전달했다.

## 4. 리뷰 요청과 기다리기

2단계에서 새로 요청할 리뷰만 같은 head로 동시에 요청한다. 이미 요청한 리뷰는 기존 요청 시각과 링크로 결과를 확인한다. 정한 리뷰가 없으면 4·5단계를 건너뛴다.

1. CodeRabbit이 대상이면 아래 명령을 백그라운드로 실행한다. 이미 요청했으면 `wait`만 실행한다. 끝나기를 기다리지 않고 바로 2로 간다. `wait`는 5분마다 확인하며 30분까지 기다린다. 명령 도구의 실행 시간 한도가 30분보다 짧으면 `wait`만 다시 부른다.

   ```bash
   bash ~/.claude/skills/pr-create/coderabbit-review.sh {owner}/{repo} {번호} request \
     && bash ~/.claude/skills/pr-create/coderabbit-review.sh {owner}/{repo} {번호} wait 30
   ```

   명령이 끝나면 마지막 줄의 상태로 다음을 정한다.

   - `reviewed {지적 수}`: CodeRabbit 리뷰가 끝났다.
   - `rate_limited {N}`: N이 30 이하면 N+1분 뒤 위 명령을 한 번 더 백그라운드로 실행한다. N이 `?`이거나 30보다 크거나 두 번째도 `rate_limited`면 다음 리뷰 가능 시각을 적고 CodeRabbit 기다림을 끝낸다.
   - `skipped`: 요약 코멘트의 Review skipped 이유를 적고 CodeRabbit 기다림을 끝낸다.
   - `in_progress`·`draft_skipped`·`paused`·`none`: 30분 안에 끝나지 않았다고 그 상태와 함께 적고 CodeRabbit 기다림을 끝낸다.
2. 사내 AI 리뷰 봇은 `~/.claude/lib/review-bots/index.md`의 요청 절에 따라 2단계에서 정한 봇 중 새로 요청할 봇만 부르고 결과를 기다린다.
3. 1·2가 모두 끝나면 리뷰마다 한 줄로 알린다: 리뷰어, 상태, 지적 수나 판정, PR이나 Slack 스레드 링크.

→ 완료: 정한 리뷰마다 요청했거나 요청하지 못한 이유를 알렸고, 리뷰마다 상태와 지적 수나 판정을 링크와 함께 알렸다.

## 5. 리뷰 대응

4단계에서 끝난 리뷰에 지적이 있을 때만 1단계의 작업 디렉토리에서 수행한다.

1. 모으기: 끝난 리뷰마다 기존 답글을 확인하고 아직 대응하지 않은 지적을 모아 번호 목록(리뷰어 · 파일:라인 · 요약 · 답할 곳)으로 보여 준다. 답할 곳은 줄 코멘트 id이고, 줄 코멘트가 아닌 지적은 PR 코멘트다.
   - CodeRabbit: `coderabbitai[bot]`의 줄 코멘트 가운데 답글이 아닌 것과, 리뷰 본문의 Nitpick comments·Outside diff range comments 항목이다.

     ```bash
     gh api repos/{owner}/{repo}/pulls/{번호}/comments --paginate \
       --jq '.[] | select(.user.login == "coderabbitai[bot]" and .in_reply_to_id == null) | {id, path, line: (.line // .original_line), body}'
     gh api repos/{owner}/{repo}/pulls/{번호}/reviews --paginate \
       --jq '.[] | select(.user.login == "coderabbitai[bot]") | .body'
     ```

   - 사내 AI 리뷰 봇: `~/.claude/lib/review-bots/index.md`의 지적 모으기 절대로 모은다.
2. 확인: 지적마다 지금 HEAD의 해당 코드를 읽어 지적이 맞는지와 이미 처리됐는지 본다. 틀렸거나 이미 처리된 지적은 남김으로 두고 근거 파일:라인을 적는다.
3. 반영: `~/.claude/lib/review/apply.md`를 Read하고 남김이 아닌 지적에 수행한다. 보류한 커밋이나 미검증 수정이 있으면 남은 작업을 알리고 멈춘다.
4. push: 새 커밋이 있으면 `~/.claude/lib/push.md`의 push 절과 PR 갱신 절을 수행한다.
5. 답글: 지적마다 결과를 `~/.claude/lib/pr-rules.md` 리뷰 대응 절대로 답한다. 줄 코멘트는 그 스레드에 답하고, 줄 코멘트가 아닌 지적은 리뷰어마다 PR 코멘트 하나에 모아 답한다. 답글은 파일로 써서 넘긴다.

   ```bash
   gh api -X POST repos/{owner}/{repo}/pulls/{번호}/comments/{코멘트 id}/replies -F body=@{답글 파일}
   gh pr comment {번호} -R {owner}/{repo} --body-file {답글 파일}
   ```

6. 대응표를 알린다: 지적마다 리뷰어 · 파일:라인 · 결과(AUTO-FIXED · 승인 후 수정 · 보류 · 기각 · 남김) · 답글 링크.

→ 완료: 모은 지적마다 결과와 답글이 있고, 반영한 수정이 커밋돼 push됐으며, 대응표를 알렸다.

## 6. Ready 전환

지적마다 답했고, 마지막 push의 필수 CI가 통과했고, 사용자가 본문에 쓰기로 한 글이 남아 있지 않으면 묻지 않고 Ready로 바꾼다. `~/.claude/lib/review-bots/index.md`에 이 저장소가 Ready 전환 때 달 라벨이 있으면 함께 단다. 조건이 하나라도 빠졌으면 Draft로 두고 빠진 조건을 알린다.

```bash
gh pr ready {번호} -R {owner}/{repo}
gh pr edit {번호} -R {owner}/{repo} --add-label {라벨}
gh pr view {번호} -R {owner}/{repo} --json isDraft,labels
```

→ 완료: `isDraft`가 `false`이고 정한 라벨이 달렸음을 확인해 알렸거나, Draft로 둔 이유를 알렸다.
