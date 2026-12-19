---
name: implement-review
description: 내 PR이나 구현 커밋을 리뷰해 달라고 할 때 위험도에 맞춘 리뷰어로 리뷰한다. 다시 리뷰할 때는 직전 리뷰 뒤 커밋만 보고, `--full`이면 처음부터 다시 본다. 발견마다 고치거나 하나씩 물어 반영하고, 테스트 통과 후 수정분을 별도 커밋한다. 다른 사람의 PR 리뷰에는 쓰지 않는다.
argument-hint: "[PR URL | 기준 ref] [--full]"
model: claude-opus-5-5
effort: xhigh
---

`~/.claude/lib/skill-agents.md`를 Read하고 `skill-xhigh`로 수행한다.

## 1. 리뷰 준비

저장소 루트에 `PROJECT-CONFIG.md`가 있는 개인 프로젝트는 `~/.claude/lib/side-project.md`의 커밋 절대로 커밋할 브랜치의 작업 트리를 작업 디렉토리로 쓴다. 리뷰 worktree와 리뷰 브랜치를 만들고 정리하는 단계는 건너뛴다. 작업 트리의 미커밋 변경은 리뷰에서 빼고 결과에 한 줄로 적는다. 수정은 이번 범위의 파일만 경로를 지정해 그 브랜치에 새 커밋으로 남긴다.

PR 링크가 있으면 `~/.claude/lib/review/prepare.md`를 Read하고 PR 링크와 클론 절을 수행한다. 작업 디렉토리와 diff 파일 경로도 그 문서를 따른다. 링크가 없으면 범위 모드 절에서 기준 ref와 경로를 정한다. head가 체크아웃된 트리 `{T}`를 찾는다.

`implement`에서 기준·대상 커밋을 받았으면 `{base_ref}`와 `{리뷰 대상}`을 각각 그 SHA로 고정한다. 직접 요청한 리뷰의 `{리뷰 대상}`은 `{head}`다.

```bash
git -C {클론} worktree list --porcelain    # "branch refs/heads/{head}" 줄이 든 블록의 "worktree" 줄이 {T}다
```

작업 디렉토리나 `teddy/review/{head}` 브랜치가 이미 있으면, `teddy/review/{head}`가 없거나 `git -C {클론} merge-base --is-ancestor teddy/review/{head} {head}`가 참일 때만 지우고 다시 만든다. 작업 디렉토리는 `git -C {클론} worktree remove {작업 디렉토리}`로 지우고, `{T}`가 있으면 `teddy/review/{head}`를 `git -C {T} branch -d teddy/review/{head}`로 지운다. 그 밖의 경우나 remove나 `branch -d`가 거절하면 사용자에게 묻는다.

- `{T}`가 있으면: `git -C {T} status --short`에 나온 미커밋 변경과 untracked 파일은 리뷰에서 빼고 결과에 한 줄로 적는다(다른 세션의 미커밋이 섞일 수 있다). 그다음 `git -C {클론} worktree add -b teddy/review/{head} {작업 디렉토리} {리뷰 대상}`로 리뷰 브랜치를 올린다.
- `{T}`가 없으면 직접 요청은 `git -C {클론} worktree add {작업 디렉토리} {head}`, 구현이 넘긴 커밋은 `git -C {클론} worktree add -b teddy/review/{head} {작업 디렉토리} {리뷰 대상}`으로 연다.

대상 SHA를 전달받지 않은 PR 리뷰에서는 worktree를 만든 뒤 받아 온 원격 head와 작업 디렉토리의 HEAD를 비교한다. 원격 head가 앞서 있으면 작업 디렉토리에서 `git merge --ff-only origin/{head}`로 갱신하고, 로컬이 앞서 있으면 로컬 구현 커밋을 보존한다. 서로 갈라졌거나 ff가 실패하면 대상 커밋을 사용자에게 확인한다. 이 확인을 마친 뒤 아래 증분 판정을 하고 diff를 생성한다.

기본은 전체 diff다. `--full`이나 전체 리뷰 요청이 없으면 연결된 계획 파일(`~/.claude/lib/coding/load-rules.md` 5번의 `plan.md`)과 같은 디렉토리의 `review-log.md`에서 이 head의 마지막 리뷰 항목을 찾는다. 끝 커밋이 있고 HEAD의 조상이면 그 커밋부터 증분 diff를 만든다.

`implement`가 넘긴 범위에서는 직전 리뷰 끝 커밋이 기준 SHA와 같거나 그 후손이고 동시에 대상 SHA의 조상일 때만 증분 시작으로 쓴다. 그 밖에는 전달받은 기준부터 대상까지 본다.

`~/.claude/lib/review/diff.md`대로 diff를 생성한다. 변경 파일이 0개면 범위를 알리고 리뷰 worktree와 이번에 만든 리뷰 브랜치를 정리한다. 증분이면 `--full`을 안내한다. 연속 작업이면 4단계의 계획 대조·기록·결과 보고로 이동한다. 직전 검증 결과와 미확인 항목을 인계하고 새로 수행한 검증을 구분한다.

`/guard`가 활성화돼 있으면 리뷰 worktree와 이번 작업의 계획 문서 디렉토리를 편집 범위에 포함한다.

→ 완료: prepare.md나 범위 모드 절의 완료 기준을 만족했고, `{T}` 유무와 전체·증분 여부, 모든 리뷰어에게 전달할 기준 커밋·대상 커밋·diff 파일이 정해졌다.

## 2. 문제 지점 찾기

연결된 계획이 있으면 이번 범위에서 바꾸거나 유지하기로 한 결과를 구현과 테스트 또는 실행 기록에 대조한다. 입력은 같아도 다른 결과를 내는 구현이 검증을 통과한다면 그 사례를 발견에 넣어 3단계에서 처리한다. 계획에 `## 상황 점검`이 있으면 `정함` 줄마다 적힌 확인 시험이 그 동작을 실제로 검사하는지 본다. 증분 리뷰에서는 직전 리뷰 뒤 달라진 경로와 아직 검증하지 못한 결과를 확인한다.

`~/.claude/lib/review/find-issues.md`를 Read하고 1단계의 작업 디렉토리와 diff 파일로 수행한다. 증분 리뷰의 의도는 증분 커밋 메시지와 최신 승인에서 확인한다.

`~/.claude/lib/review/find-issues.md` 1절의 Risk가 HIGH이면, 서브에이전트 병렬 리뷰 절의 리뷰어와 같은 배치에서 Skill 도구로 `code-review`를 부른다. 인자는 `max` 뒤에 1단계의 diff 파일 경로 전부·기준 커밋·대상 커밋·작업 디렉토리 절대경로와 적재한 규칙·계획·승인 출처를 붙인다. PR 링크는 맥락으로만 전달하고, 리뷰 범위는 같은 diff 파일을 읽게 한다. 도구가 ref만 받으면 `{기준 커밋}..{대상 커밋}`을 쓰고 전달한 diff와 같은 범위인지 확인한다. 결과 통합 절은 code-review 결과가 돌아온 뒤 수행하고, 그 발견을 다른 리뷰어의 발견과 합쳐 출처를 `code-review`로 적는다.

→ 완료: 참여한 모든 리뷰어의 발견이 이슈 리포트 하나에 모였다.

## 3. 수정 적용

`~/.claude/lib/review/apply.md`를 Read하고 1단계 작업 디렉토리에서 2단계 발견에 적용한다.

→ 완료: 발견마다 처리 결과가 있고 수정분의 검증과 커밋 상태가 확인됐다.

## 4. 마감

```
Review: N 이슈 (CRITICAL X · INFO Y) · 범위: 전체 또는 증분 {기준 커밋}..{대상 커밋}
Auto-fixed: Z · 승인 후 수정: W · 남은 항목: V (보류 · 기각 · 남김)
리뷰어별: 코드 A · 언어 B · 관점 C · 보안 S · code-review R · 교차 리뷰 D · 교차 적대 검증 E
```

요약을 보내기 직전에 2단계에서 같은 이슈를 합친 목록으로 N과 심각도별 건수를 센다. N이 3단계 처리 결과의 합과 일치하는지 대조한다. 여러 리뷰어가 찾은 이슈는 N에서 한 번, 리뷰어별 건수에서는 해당 리뷰어마다 한 번 센다.

2단계에서 diff를 최신 의도, 관련 문서와 PR 제목·본문(범위 모드는 관련 문서)에 대조한 결과를 쓴다. 그 뒤 달라졌거나 아직 확인하지 못한 대상은 최종 diff와 대조한다. 불일치는 보고하거나 권한이 있을 때만 사용자 작성 부분을 보존해 수정한다. 3단계의 검증 결과로 유지된 동작·승인된 변경·미확인 범위를 보고한다.

사용자가 커밋을 미뤘거나 검증을 끝내지 못했으면 리뷰 worktree와 브랜치를 보존하고 경로와 남은 작업을 알린 뒤 마친다.

수정이 있으면 작업 디렉토리의 HEAD와 3단계에서 검증을 마친 마지막 커밋이 같고 이번 범위의 미커밋 변경이 없는지 확인한다. 이후 변경이 생겼으면 3단계의 검증·커밋 기준을 적용한 뒤 반영한다.

1단계에서 `{T}`가 있었고, 수정이 없거나 반영한 수정을 모두 커밋했을 때만 리뷰 브랜치를 head에 ff로 반영하고 리뷰 worktree를 지운다. ff가 실패하면 멈추고 묻는다.

```bash
git -C {T} merge --ff-only teddy/review/{head}
git -C {클론} worktree remove {작업 디렉토리}
git -C {T} branch -d teddy/review/{head}
```

`{T}`가 없고 구현이 넘긴 SHA로 리뷰 브랜치를 만들었으면, 수정 커밋이 있을 때 작업 디렉토리에서 `git switch {head}` 후 `git merge --ff-only teddy/review/{head}`로 반영한다. 브랜치가 다른 곳에서 사용 중이거나 ff가 실패하면 확인할 경로와 두 커밋을 알리고 보존한다. 수정을 반영했거나 수정이 없으면 이번에 만든 작업 디렉토리와 리뷰 브랜치를 정리한다. 직접 요청으로 head에서 커밋했으면 그 worktree의 경로를 알린다.

리뷰 기록을 연결된 계획 파일과 같은 디렉토리의 `review-log.md` 끝에 더한다. 끝 커밋은 리뷰 수정 커밋을 head에 반영했으면 그 커밋, 아니면 대상 커밋이다. 계획 파일을 찾지 못했으면 기록할 곳이 없다고 알린다.

```
## {YYYY-MM-DD} {head} {전체|증분} {기준 커밋}..{대상 커밋}
끝 커밋: {끝 커밋}
- {보류|기각|남김} · {파일:라인} · {발견 요약} · {이유}
```

연속 작업은 이 단계에서 마친다. `plan.md`의 목표와 최종 커밋을 대조하고, `review-log.md`에 처리 결과를 남긴 뒤 사용자에게 검증 결과와 남은 항목을 전달한다.

→ 완료: 요약과 검증 결과를 냈고, 검증을 통과한 수정 커밋이 head에 들어갔거나(`{T}`가 있었으면 ff 반영과 리뷰 worktree 정리까지) 사용자가 커밋을 미뤘다. `review-log.md`에 이번 리뷰 항목을 더했거나, 계획 파일이 없다고 알렸다.

## 범위 모드

1. 현재 작업 트리에서 `git rev-parse --path-format=absolute --git-common-dir`로 얻은 공용 Git 디렉토리의 부모를 메인 클론 `{클론}`으로 정한다. `{repo}`는 그 클론의 디렉토리 이름, `{head}`는 현재 작업 트리의 `git branch --show-current`다.
2. `~/.claude/lib/review/diff.md`의 기준 ref 선택 절로 `{base_ref}`를 고른다. 원격 ref면 메인 클론에서 해당 원격을 fetch한 뒤 그 ref를 확정한다.
3. 작업 디렉토리는 `{클론}/.claude/worktrees/review-{head}`다. head의 `/`를 `-`로 바꾼 이름을 `{범위명}`으로, diff 파일을 이번 리뷰의 임시 디렉토리 아래 `{repo}-{범위명}.diff`로 정한다.

→ 완료: base_ref·head·작업 디렉토리·diff 파일 경로가 정해졌다.
