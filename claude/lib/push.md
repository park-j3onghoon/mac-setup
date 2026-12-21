대상은 현재 작업 디렉토리의 브랜치다. 그 절대경로를 적어 두고 git 명령은 `git -C {작업 디렉토리}`로 부르며, `git -C {작업 디렉토리} branch --show-current`·`git -C {작업 디렉토리} status --short --branch`·`gh repo view --json nameWithOwner -q .nameWithOwner`·`gh pr list --head {브랜치} --json number,url,author`로 브랜치·`{owner}/{repo}`·PR 번호와 작성자를 정한다.

## push

먼저 `~/.claude/lib/pr-rules.md`를 Read하고 그 문서의 push 직전 커밋 범위 확인을 한다. 그다음 `~/git/mac-setup/mac/git/prepush-checks run`을 작업 디렉토리에서 Bash 기한 600000ms로 돌리고 종료 코드를 받을 때까지 기다린다. 그 레포 CI의 린트와 테스트를 push할 커밋에 돌리는 명령이고, push 훅도 같은 검사를 돌려 실패하면 push를 거부한다. 통과한 커밋은 다시 돌리지 않는다. 10분을 넘길 레포는 `run_in_background`로 돌리고 끝난 알림을 기다린다. Codex는 `.git`에 쓰고 네트워크를 쓰므로 `exec_command`의 `sandbox_permissions="require_escalated"`로 돌리고, `session_id`를 돌려주면 `write_stdin`으로 `exit_code`가 나올 때까지 기다린다. 실패하면 출력 끝과 출력에 적힌 전체 로그에서 실패를 찾아 고쳐 새 커밋을 만들고 다시 돌린다. `no checks for repo` 경고가 나오면 그 레포는 아직 검사 설정이 없으니 pr-rules.md의 push 전 확인(테스트·빌드)을 직접 한다. 그다음 사람 리뷰를 받은 PR인지 본다. 사람 리뷰는 PR 리뷰 가운데 계정 `type`이 `User`이고 PR 작성자가 아니며 사내 AI 리뷰 봇이 사람 계정으로 단 리뷰가 아닌 리뷰다. `~/.claude/lib/review-bots/index.md`가 있으면 Read하고 그 문서 봇 리뷰 판별 절의 명령으로 사람 리뷰 계정을 센다. 파일이 없으면 아래 명령으로 센다.

```bash
gh api repos/{owner}/{repo}/pulls/{번호}/reviews --paginate \
  --jq '.[] | select(.user.type == "User" and .user.login != "{작성자}") | .user.login' | sort -u
```

- PR이 없거나 사람 리뷰가 없으면 직접 push한다. origin에 없는 브랜치면 `push -u origin {브랜치}`로 올린다.

  ```bash
  git -C {작업 디렉토리} push
  ```

- 사람 리뷰가 있으면 리뷰어 이름과 명령을 보여 주고, 사용자가 `!` 접두사로 실행하기를 기다린다.

  ```
  ! git -C {작업 디렉토리 절대경로} push
  ```

push한 브랜치를 base로 쓰는 열린 PR이 있으면(`gh pr list --base {브랜치} --json number,headRefName`) 그 목록을 보여 주고, `~/.claude/lib/pr-rules.md`의 stacked PR 절을 따라 전파할지 묻는다. 전파한 브랜치도 이 절 규칙대로 push한다.

→ 완료: push 출력이 대화에 들어왔고 실패가 없으며, base로 쓰는 열린 PR이 있었으면 사용자가 전파 여부를 답했고 전파한 브랜치도 push됐다.

## PR 갱신

PR이 없으면 이 절을 건너뛰고 PR이 없다고 알린다.

PR이 있으면 `gh pr view {번호} --json title,body`로 지금 제목·본문을 읽고, 지금 코드와 어긋난 문장을 고친 안을 보여 준 뒤 승인받아 `gh pr edit`로 바꾼다. AI가 쓴 글이 `~/.claude/lib/pr-rules.md` PR 본문 절의 구조와 다르면 고친 안에서 그 구조로 맞춘다. 구분 줄 위 사용자가 쓴 글이 코드와 어긋나면 그 글은 두고 어긋난 곳을 알린다. 본문에 구분 줄이 없으면 본문 전체를 AI가 쓴 글로 보고, 고친 안의 맨 위에 구분 줄을 넣는다.

본문을 바꿀 때는 바꾸기 직전에 게시본을 다시 읽고 고칠 문장만 바꾼다. 봇이 덧붙인 블록(추적용 HTML 주석)은 그대로 두고, 바꾼 뒤 다시 읽어 그 블록이 남았는지 확인한다. 사라졌으면 바꾸기 직전에 읽은 게시본의 블록을 그 자리에 되살려 다시 바꾼다.

→ 완료: PR이 없다고 알렸거나, 제목·본문이 지금 코드와 맞거나 승인받은 고친 안으로 바뀌었다.
