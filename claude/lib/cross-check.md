지금 도는 에이전트가 Claude면 Codex로, Codex면 Claude로 검증한다. 다른 AI는 읽기 전용으로 부른다. 대상에 따라 diff 리뷰, diff 적대 검증, diff가 없는 파일 적대 검증 가운데 한 행을 쓴다.

## 고정한 diff 파일

호출자가 diff 파일을 전달했으면 그 파일 전부·기준 커밋·대상 커밋·대상 경로·적용 규칙과 승인 출처를 작업 지시에 넣는다. PR 링크나 ref에서 diff를 다시 계산하는 대신 같은 파일을 읽고 대상 경로의 코드로 확인하게 한다.

| 에이전트 | 명령 |
|---|---|
| Claude에서 Codex로 | 대상 경로에서 `node "$CODEX_SCRIPT" task --background "{diff 파일 경로 전부}를 읽고 {기준 커밋}..{대상 커밋}의 변경을 검증하라. 코드는 {대상 경로}에서 확인하라. {적용 규칙과 승인 출처} {리뷰 초점}"` |
| Codex에서 Claude로 | 대상 경로에서 `claude -p "{diff 파일 경로 전부}를 읽고 {기준 커밋}..{대상 커밋}의 변경을 검증하라. 코드는 {대상 경로}에서 확인하라. {적용 규칙과 승인 출처} {리뷰 초점}" --allowedTools "Read,Grep,Glob"` |

리뷰 초점은 diff 리뷰면 버그·회귀·빠진 테스트를 file:line으로 찾기, diff 적대 검증이면 운영 실패 경로와 전제 검증으로 쓴다. Claude에서 Codex로 실행할 때의 스크립트 경로와 실행·회수는 아래 해당 절을 따른다. 파일 없이 ref로 diff 검증을 시작하면 기준 ref의 완전한 이름을 `{base_ref}`로 확정하고 아래 명령을 쓴다.

## Claude에서 Codex로

codex-companion 플러그인을 Bash로 부른다.

```bash
CODEX_SCRIPT=$(ls ~/.claude/plugins/cache/openai-codex/codex/*/scripts/codex-companion.mjs 2>/dev/null | head -1)
```

| 대상 | 명령 |
|---|---|
| diff 리뷰 | `(cd {대상 경로} && node "$CODEX_SCRIPT" review --background [--base {base_ref}] [--scope auto\|working-tree\|branch])` |
| diff 적대 검증 | `(cd {대상 경로} && node "$CODEX_SCRIPT" adversarial-review --background [--scope …] [focus text])` |
| diff가 없는 파일(계획서 등) 적대 검증 | `node "$CODEX_SCRIPT" task --background "<절대경로>를 읽고 설계 선택·가정·트레이드오프·실패 모드를 공격적으로 검증하라. git diff는 무시하라."` |

대응 diff가 없거나 무관한 변경이 섞여 있으면 `task`를 쓴다. Codex는 `--write` 없이 읽기 전용으로 부른다. `skill-xhigh`의 교차 검증은 고정한 파일과 리뷰 초점을 `task --fresh --background --model gpt-6.2-astra --effort xhigh`에 넘긴다. ref만 있으면 기준 ref와 대상 커밋, diff 범위와 검토할 경로를 같은 task에 넘긴다. 다른 호출은 기존 `~/.codex/config.toml` 설정을 쓴다. 사용법은 위 표에서 찾는다: adversarial-review·task 뒤에 붙인 `--help`나 모르는 옵션은 리뷰 초점·작업 지시로 들어가 실제 job이 뜬다.

### 실행과 회수

블로킹으로 도는 호출(`review`·`adversarial-review`와 아래 `status --wait`)은 Bash `run_in_background: true`로 띄운다.

1. `task`는 `--background`를 붙여 띄우고, 출력의 `started in the background as <id>`에서 job-id를 읽는다. `review`·`adversarial-review`는 결과를 stdout으로 회수하고, job-id는 띄운 뒤 `status --all`에서 찾는다. `status`·`result`·`cancel`은 job을 띄운 경로에서 부른다.
2. job-id로 5분씩 끊어 완료를 기다린다.
   ```bash
   node "$CODEX_SCRIPT" status --wait <job-id> --timeout-ms 300000 --poll-interval-ms 5000
   ```
   대기가 끝났는데 job이 아직 진행 중이면 상태와 마지막 진행 기록 뒤 지난 초를 본다.
   ```bash
   node "$CODEX_SCRIPT" status <job-id> --json | python3 -c 'import json,os,sys,time; j=json.load(sys.stdin)["job"]; print(j["status"], int(time.time() - os.path.getmtime(j["logFile"])))'
   ```
   300초 미만이면 대기 명령을 다시 건다. 300초 이상이면 멈춘 job으로 보고 4로 간다.
3. `node "$CODEX_SCRIPT" result <job-id>`로 회수한다. phase가 `failed`면 4로 간다.
4. 멈춘 job은 `cancel <job-id>`한다. 오류가 명령 실행기 `codex-code-mode-host`를 찾지 못했다는 내용이면 그 폴더의 중계 프로세스가 codex-cli를 올리기 전에 뜬 것이다. 다른 세션이 쓰는 중계는 그대로 두고, scratchpad의 빈 폴더에서 같은 작업을 다시 띄워 저장소는 `git -C {대상 경로}`로 읽게 하고 바꾼 경로와 이유를 결과에 적는다. 그 밖에 멈추거나 실패한 job은 결과 취급 절대로 대체한다.

완료는 그 job-id의 phase로만 판단한다.

## Codex에서 Claude로

`claude -p`를 Bash로 부르고 도구는 `--allowedTools "Read,Grep,Glob"`만 준다. `skill-xhigh`의 교차 검증은 아래 `claude -p`에 `--model claude-opus-5-5 --effort xhigh`를 붙인다. 결과는 stdout으로 받는다. `claude` 명령은 처음부터 샌드박스 밖 실행을 요청한다(`sandbox_permissions: "require_escalated"`). 샌드박스가 키체인과 네트워크를 막아서 로그인돼 있어도 `Not logged in`이나 `loggedIn: false`가 나오므로, 이 결과로 사용자에게 로그인을 요청하지 않는다.

| 대상 | 명령 |
|---|---|
| diff 리뷰 | `(cd {대상 경로} && git diff {base_ref}...HEAD \| claude -p "이 diff를 리뷰하라. 버그·회귀·빠진 테스트를 file:line과 함께 낸다." --allowedTools "Read,Grep,Glob")` |
| diff 적대 검증 | `(cd {대상 경로} && git diff {base_ref}...HEAD \| claude -p "이 diff가 실제 운영에서 어떻게 깨질 수 있는지 공격적으로 검증하라. {리뷰 초점}" --allowedTools "Read,Grep,Glob")` |
| diff가 없는 파일(계획서 등) 적대 검증 | `claude -p "<절대경로>를 읽고 설계 선택·가정·트레이드오프·실패 모드를 공격적으로 검증하라." --allowedTools "Read,Grep,Glob"` |

## 결과 취급

다른 AI 호출이 멈추거나 실패하면(`claude -p`는 10분 안에 끝나지 않거나 0이 아닌 코드로 끝나면) 어느 명령이 멈췄거나 실패했는지와 오류 원문을 사용자에게 알리고 자체 적대 점검으로 대체한다. 다른 AI의 발견은 모두 원래 뜻대로 싣는다. 내 판단이 다르면 두 판단을 같이 적는다. diff 리뷰와 diff 적대 검증의 발견은 대상 경로의 코드로 사실을 검증한 뒤 반영한다.
