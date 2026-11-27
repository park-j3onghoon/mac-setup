## 기준 ref 선택

사용자가 지정한 기준 ref, 승인된 계획에 기록한 기준 ref, 현재 PR의 base, 원격 기본 브랜치 순으로 병합 대상을 고른다. stacked PR이면 의존하는 PR의 브랜치가 base다. 로컬 브랜치의 추적 대상(`@{upstream}`)을 병합 대상으로 추정하지 않는다. `gh pr view {head} --json state,baseRefName`에서 열린 PR을 찾으면 base 브랜치의 원격 ref를, 열린 PR이 없으면 원격 HEAD가 가리키는 ref를 쓴다. 조회 실패 등으로 대상을 특정할 수 없으면 기준을 묻는다.

## 전체 diff

입력은 메인 클론 `{클론}`·리뷰 worktree `{작업 디렉토리}`·기준 ref `{base_ref}`·diff 저장 경로다. `{base_ref}`는 원격 접두사까지 포함한 ref나 커밋 해시로 받고 그대로 사용한다.

원격 ref 최신화는 메인 클론에서 fetch로 마친다. 작업 파일이나 체크아웃된 브랜치를 바꾸는 pull·reset 대신 Git 객체와 ref를 갱신한다. 리뷰할 worktree의 HEAD를 대상 커밋으로, 기준 ref와의 merge-base를 기준 커밋으로 고정한다.

```bash
REVIEW_HEAD_SHA=$(git -C "{작업 디렉토리}" rev-parse HEAD)
REVIEW_BASE_SHA=$(git -C "{클론}" merge-base "{base_ref}" "$REVIEW_HEAD_SHA")
git -C "{클론}" log --format='%h %s%n%n%b' "$REVIEW_BASE_SHA..$REVIEW_HEAD_SHA"
git -C "{클론}" diff --no-ext-diff --no-textconv --stat "$REVIEW_BASE_SHA" "$REVIEW_HEAD_SHA"
git -C "{클론}" diff --no-ext-diff --no-textconv "$REVIEW_BASE_SHA" "$REVIEW_HEAD_SHA" > "{diff 파일}"
```

## 증분 diff

직전 리뷰의 끝 커밋이 있으면 첫 부모 줄기에서 일반 커밋의 변경과 두 부모 merge의 자동 병합 결과에서 사람이 바꾼 부분을 시간순으로 담는다. `git -C "{클론}" rev-list --first-parent --min-parents=3 "{끝 커밋}..{대상 커밋}"`에 결과가 있으면 전체 diff로 전환한다. 각 Git 명령의 성공을 확인하고, 지원하지 않는 `--remerge-diff` 등으로 증분을 만들 수 없으면 이유를 알리고 전체 diff를 다시 만든다.

```bash
REVIEW_HEAD_SHA=$(git -C "{작업 디렉토리}" rev-parse HEAD)
REVIEW_BASE_SHA=$(git -C "{클론}" rev-parse "{끝 커밋}")
RANGE="$REVIEW_BASE_SHA..$REVIEW_HEAD_SHA"
git -C "{클론}" log --first-parent --reverse --remerge-diff -p --no-ext-diff --no-textconv --format='commit %H%n%n%w(0,4,4)%B' "$RANGE" > "{diff 파일}"
git -C "{클론}" log --first-parent --remerge-diff --name-only --format= "$RANGE" | sort -u | grep -c .
```

두 번째 명령은 패치에 등장하는 고유 경로 수를 센다. Git과 sort가 성공했고 `grep -c .`이 0을 출력하고 종료 코드 1을 반환하면 파일 수는 0이다. 패치 생성이 끝나고 파일 수가 0이면 커밋 메시지가 있어도 검토할 증분이 없다고 알린다.

## 리뷰에 전달할 범위

전체 또는 증분 여부, `{base_ref}`, `REVIEW_BASE_SHA`, `REVIEW_HEAD_SHA`, 커밋 목록, diff 파일 경로, 변경 파일 수를 기록한다. 전체 diff 생성에 실패하면 오류를 알리고 멈춘다.

모든 리뷰어와 다른 AI에 같은 diff 파일과 두 해시를 전달한다. ref나 PR 링크에서 diff를 다시 계산하는 대신 이 파일을 읽게 한다. diff가 1000줄을 넘으면 파일별 사본을 나누고 모든 리뷰어에게 같은 파일 목록을 준다. 리뷰 중에는 이 diff 파일을 유지하고, 수정 후 최종 확인용 diff는 별도 파일로 만든다.

→ 완료: 메인 클론에서 고정한 두 커밋의 diff가 저장됐고, 모든 리뷰어가 같은 diff 파일과 대상 커밋의 코드를 본다.
