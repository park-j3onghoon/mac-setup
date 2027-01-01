# Claude Code 개인용 계정 자동 전환

기본 Claude Code 프로필의 여러 세션을 유지하면서 계정 인증을 함께 교체한다.
우선 계정의 사용률이 90% 이상이면 대체 계정으로 옮기고, 우선 계정의 한도가
초기화되어 다시 쓸 수 있으면 돌아온다. 계정별 이메일은 공개 코드에 넣지 않고
`private/claude/account-switcher/config.json`에 저장한다.

Python 3.10 이상, macOS 기본 Security/CoreFoundation 프레임워크와
`/usr/bin/security`를 사용한다. 추가 패키지나 외부 계정 전환기는 설치하지 않는다. 2026-11-13에 Claude Code 2.1.323의 기본
`~/.claude` 프로필에서 실제 계정 전환과 공식 CLI의 로그인 읽기를 확인했다.

버전 숫자 일치 대신 설치된 실행 파일의 인증 구조·잠금 경로와 공식 CLI의
`auth status --json` 결과를 검사한다. 패치 버전이 바뀌어도 이 조건을 만족하면
계속 동작한다. 실제 저장 구조나 로그인 방식이 달라지면 인증을 덮어쓰지 않는다.
검사하는 잠금 경로에는 Claude Code 2.1.333이 로그인 저장소를 고쳐 쓸 때 잡는 `.storage-write` 잠금도 있다.
서비스는 이 검사를 실행 파일(경로, 장치, inode, 크기, 수정 시각)이 바뀔 때만 다시 한다. 통과 결과는
상태 폴더 `compatibility.json`에 남겨 다음 프로세스도 다시 쓴다. 이 기록의 `credential_contract`는 실행
파일에서 찾는 표식(인증 구조와 잠금 경로) 목록의 해시라서 코드가 표식을 바꾸면 다시 검사한다. 실행 파일이 없거나
`--version` 출력이 버전 번호가 아니거나 공식 CLI가 정상 종료하며 설정에 없는 로그인(로그아웃, 다른 계정, claude.ai가
아닌 로그인)을 보고한 실패는 같은 실행 파일과 로그인인 동안 그 프로세스에서 다시 검사하지 않는다. 명령을 실행하지
못했거나 실패 종료 코드나 시간 초과로 끝났거나 실행 파일이나 출력을 읽지 못한 단계는 다음 주기에 다시 검사한다.
그 사이의 로그인 읽기 실패는 주기마다 하는 `/usr/bin/security` 읽기가 잡아 멈춘다.
설정의 실행 파일이 그 경로에 없으면 halt 대신 blocked로 멈추고 그 경로와 고칠 명령을 알린다.
`switcher.py init --refresh-executable`은 다른 설정은 두고 Claude 실행 파일 경로만 다시 찾는다.
서비스를 다시 띄운 뒤부터 그 경로를 쓴다.
`config.json`의 `supported_version`은 확인 당시의 참고 버전이다.

zsh에서 `claude update`와 `codex update`는 Codex와 Claude를 함께 업데이트한다.
새 Claude 세션은 갱신된 실행 파일로 시작하고 이미 열린 세션은 재시작 시 반영된다.
공유 Codex 서버의 교체 조건은 [Codex 계정 자동 전환](../../codex/account-switcher/README.md)에 있다.

## 최초 설정

```sh
tool="$HOME/git/mac-setup/claude/account-switcher/switcher.py"
python3 "$tool" init --primary personal@example.com --fallback work@example.com --threshold 90
```

이 컴퓨터의 계정 우선순위 설정은 이미 초기화했다. `init`은 기존 설정을 덮어쓰지
않는다. 다음 설정부터 진행한다.

1. 현재 계정의 Keychain 접근을 최초 한 번 허용한다. 아래 명령만 macOS 확인창을
   띄울 수 있다. 사용자가 직접 실행하고, 계속 사용할 Python 실행 파일인지 확인한
   뒤 접근을 허용한다. 지속적인 실행에는 일회 허용 대신 지속적인 접근 승인이 필요하다.

   ```sh
   python3 "$tool" authorize
   ```

   현재 계정이 설정된 두 계정 중 하나인지 서버에서 확인하고 Keychain에 등록한다.
   토큰은 화면, 로그, 프로세스 인자, 평문 파일로 내보내지 않는다.

2. 다른 계정을 최초 한 번 로그인한다. 현재 회사 계정이라면 다음 명령을 실행한다.

   ```sh
   python3 "$tool" enroll primary
   ```

   공식 `claude auth login --email ...`을 실행하므로 브라우저 로그인이 필요하다.
   나가는 계정은 먼저 저장하며 `/logout`은 실행하지 않는다. 로그인 페이지에서
   이메일을 확인한다. 실제 계정이 기대한 이메일과 다르면 등록을 거부한다.
   새 계정을 보관한 뒤에는 등록 전 로그인을 되돌린다. 열린 세션은 그 로그인을 그대로 쓰므로 재시작하지 않는다.
   지금 로그인을 저장하지 못하면(비었거나 만료되거나 거절된 토큰) 그 계정의 지난 보관본을 두고 공식 로그인을 연다.
   이때는 되돌릴 로그인이 없어 등록한 계정이 지금 로그인으로 남는다. 429, 조회 제한 대기, 응답 없음, 서버 오류,
   잠금, 잠긴 키체인처럼 지나갈 이유로 저장하지 못하면 공식 로그인을 열지 않고 `retry enrollment later`로 멈춘다.
   공식 로그인은 지금 로그인만 가진 최신 refresh token을 버리기 때문이다. 잠시 뒤 다시 실행한다.
   이미 원하는 계정으로 로그인해 두었다면 `capture primary` 또는 `capture fallback`을 쓴다.
   브라우저가 기존 회사 계정을 자동 선택하면 CLI에 출력된 로그인 링크를 개인
   프로필이나 시크릿 창에서 열어 로그인한다. 인증 코드가 표시되면 해당 CLI
   프롬프트에 직접 입력한다. 등록이 중단되면 다음 실행에서 저장한 복구 정보를 확인한다.
   다른 로그인의 출처를 확정할 수 없으면 현재 인증을 보존한다. 등록 직전 계정으로 돌아가려면
   `python3 "$tool" restore-enrollment`를 실행한다.
   공식 로그인이 Keychain 항목을 새로 만들면 `authorize` 승인이 다시 필요할 수 있다.

   개인 계정을 하나 더 쓰려면 `config.json`에 `"personal2": "second@example.com"`을 더하고
   `private/ai-subscriptions.json`의 `subscribed`에 `claude.personal2:auto`를 넣는다. 서비스를 다시 띄운 뒤
   `python3 "$tool" enroll personal2`로 로그인한다. 로그인을 등록해 등급을 확인하기 전까지는 전환 대상에서 빠진다.

3. 화면 조작 없는 읽기와 사용량 조회를 확인한다.

   ```sh
   python3 "$tool" doctor
   python3 "$tool" once
   ```

   `doctor`는 두 계정의 등록, 현재 계정, 버전과 팝업 없는 Keychain 읽기를 확인한다.
   프로필 서버가 지금 답하지 못하면(429, 연결 실패, 그사이 만료된 토큰) 등록 실패로 보지 않고
   `unverified`에 계정별 이유를 적는다. 설치한 서비스와 `settings.json`의 `refresh_hook.py` 훅이 쓰는 Python이 있고
   `brew autoremove`에 지워지지 않는지(`interpreters`), 서비스와 훅의 상태 폴더가 같은지(`state_dir`)도 본다.
   종료 코드는 모두 확인되면 0, 고칠 것이 있으면 1, 확인하지 못한 것만 남으면 75다.
   Python 문제는 「운용」의 「Homebrew Python」에서 고친다.
   `once`는 계정 교체와 토큰 갱신을 하지 않는다. 현재 인증이 만료된 계정은
   조회 불가로 표시될 수 있다. `authorize` 후에도 권한이 거부되면 자동 실행을
   활성화하지 말고 Python 실행 파일에 대한 Keychain 승인을 확인한다.

4. 두 계정 조회가 정상이라면 백그라운드 서비스를 설치한다.

   ```sh
   python3 "$tool" service-install
   ```

   macOS launchd에서 실행되어 터미널을 닫아도 계속 동작한다. 서비스는 이 명령을 실행한
   Python으로 돈다. 시작 전 두 계정의 등록과 메타데이터 조회를 검사한다. 조회가 실패하면
   계정별 오류를 알리고 설치하지 않는다. 조회 제한만 남았으면 다시 설치할 시각도 알린다.
   훅과 zsh 관리 실행기가 읽는 상태 폴더(`ACCOUNT_SWITCHER_STATE_DIR`, 없으면 저장소의
   `private/claude/account-switcher`)와 다른 `--state-dir`로는 설치하지 않는다.
   기존 Claude 세션은 종료하지 않는다. 이 단계부터 실제 계정 인증을 교체한다.

5. 관리 실행기를 거치지 않은 기존 cmux 세션도 턴이 끝난 뒤 새 계정으로 옮기려면 `~/.claude/settings.json`의
   `hooks`에 `Stop`과 `StopFailure` 항목을 같은 내용으로 추가한다(동작은 「운용」 절).

   ```json
   "Stop": [{"hooks": [{"type": "command", "timeout": 10,
     "command": "python3 $HOME/git/mac-setup/claude/account-switcher/refresh_hook.py"}]}]
   ```

   훅은 Keychain을 읽지 않는다. 자기 대화 기록 끝을 한 번 읽어 한도 멈춤과 끊김을 확인하고
   Claude Code가 알린 백그라운드 작업 수를 남긴다. 같은 프로세스에서 그 수가 그대로면 다시 쓰지 않는다.
   멈추지도 끊기지도 않았고 교체 기록도 없으면
   세션 등록 파일과 프로세스 목록은 읽지 않고 끝난다. 멈춘 세션을 찾는 감시 프로세스가 없거나
   낡았으면 새로 띄운다(「기존 cmux 세션의 턴 종료 훅」).

   같은 `hooks`의 `UserPromptSubmit`에는 다음 훅을 더한다. 이미 `UserPromptSubmit` 항목이 있으면 그 `hooks` 목록에
   넣는다. 도우미가 `/restart`, `/exit`나 이어하기 지시를 넣는 사이 사용자가 친 글자가 섞여 제출되면 모델에 가기
   전에 막는다(「기존 cmux 세션의 턴 종료 훅」의 「입력」).

   ```json
   "UserPromptSubmit": [{"hooks": [{"type": "command", "timeout": 10,
     "command": "/bin/sh $HOME/git/mac-setup/claude/account-switcher/prompt_hook.sh python3"}]}]
   ```

   이 훅은 모델에 보낼 프롬프트를 제출할 때마다 돈다. 도우미가 넣는 중이 아니면 입력을 읽지 않고 셸에서 끝나고, 넣는 중이면
   마지막 인자의 Python으로 `prompt_hook.py`를 돌려 판정한다(2026-12-07 측정 중앙값 8.5 ms와 36 ms). 상태 폴더는
   Stop 훅과 같다(`ACCOUNT_SWITCHER_STATE_DIR`, 없으면 저장소의 `private/claude/account-switcher`).

## 규칙

Claude 전환기의 `config.json`에서 `"policy": "earliest-reset"`을 선택하면
전체 주간 한도(`seven_day`)가 먼저 초기화되는 계정부터 쓴다.
이번 주기에 읽지 않은 쉬는 계정은 마지막으로 읽은 주간 초기화 시각으로 순서를 정한다.
그 계정으로 넘어갈지는 이번 주기에 새로 읽은 사용량으로만 정한다.
검사하는 한도는 모두 각 계정의 `threshold`와 비교하며 설정 기본값은 90%다.
먼저 초기화되는 계정을 한도에 걸릴 때까지 쓰려면 `threshold`를 100으로 둔다. 이때 5시간이나 주간 사용률이
100%로 표시돼도 계속 쓴다. 검사하는 한도에 서버 잠금(`locked_reason`)이 있거나 그 한도의 실제 거절
기록(`usage_limit_reached`)이 있을 때 다음 계정으로 넘긴다. 사용량 조회 제한(`http_429`)만으로는 넘기지 않는다.
한도에 걸린 순간의 응답과 서브에이전트 작업은 끊길 수 있고 재시작 도우미가 전환 뒤 이어 간다.
조회가 빠지거나 주간 초기화 시각이 지나면 새 값을 받을 때까지 계정을 유지한다.
두 계정이 모두 기준에 닿았을 때는 아래 기본 규칙과 같다.

대시보드에서 회사 또는 개인을 골라 「계정 고정」을 누르면 선택한 로그인만 쓴다.
해당 구독의 한도에 닿거나 인증을 갱신할 수 없어도 자동으로 다른 계정에 넘기지 않는다.
「규칙 적용」은
`preference.json`의 `preferred`를 `null`로 저장해 자동 선택을 재개한다.

기본 규칙(`priority`)의 동작은 다음과 같다.

| 조건 | 동작 |
|---|---|
| 우선 계정이 검사하는 모든 한도에서 90% 미만 | 우선 계정 사용 |
| 우선 계정이 90% 이상, 대체 계정은 여유 있음 | 대체 계정으로 전환 |
| 우선 계정 초기화 시각 도달 | 사용량 재조회 후 복귀 판단 |
| 주간 또는 기본 모델의 모델별 사용률이 90% 이상 | 우선 계정 복귀 보류 |
| 사용량 조회 실패 또는 데이터 누락 | 해당 계정으로 전환하지 않음 |
| 두 계정 모두 90% 이상 | 추가 전환을 멈추고 초기화 재확인 |
| 지금 계정이 100%이거나 잠김, 다른 계정은 100% 미만이고 잠기지 않음 | 다른 계정이 90% 이상이어도 그 계정으로 전환 |

서비스는 주기마다 판단 이유를 `runtime.json`과 `switcher_health.json`의 `reason`, 바뀔 때 `service.log`에 남긴다.
조회값은 90초 안에 읽었고 판단에 넣는 모든 한도의 사용률이 있을 때만 확인된 값이다(`switchcore/policy.py`).

| 이유 | 뜻 | 쓰는 계정 |
|---|---|---|
| `primary_available` | 우선 계정의 확인된 값이 모든 한도에서 기준 미만 | 우선 계정 |
| `fallback_available` | 우선 계정의 최근 값이 기준 이상이고 대체 계정의 확인된 값은 기준 미만 | 대체 계정 |
| `primary_unverified` | 다시 로그인할 필요가 없는 우선 계정의 값이 없거나 90초보다 오래됐고, 최근 값으로 기준 이상인 것도 아님 | 지금 계정 유지 |
| `active_blocked` | 모든 계정이 기준 이상인데 지금 계정은 100%이거나 잠겼고 다른 계정은 100% 미만 | 다른 계정 |
| `no_verified_capacity` | 확인된 값으로 기준 미만인 계정이 없음 | 바꾸지 않음 |
| `weekly_unverified` | (`earliest-reset`) 어느 계정의 주간 사용률이나 초기화 시각이 없거나 이미 지남 | 바꾸지 않음 |
| `account_pinned`, `pinned_account_unverified` | 계정 고정 중. 고정한 계정의 값이 확인되지 않으면 뒤쪽 | 고정 계정, 바꾸지 않음 |
| `active_reauthentication_required` | 지금 로그인이 비었거나 401이고 보관본과 같아, 확인된 대체 계정으로 넘김 | 대체 계정 |
| `active_authentication_unverified`, `slept_during_poll` | 지금 로그인을 확인하지 못했거나 조회하는 사이 Mac이 잠듦 | 바꾸지 않음 |

우선 계정이 기준을 넘어 대체 계정을 쓰는 동안에는 우선 계정을 다시 읽은 직후 주기는 `fallback_available`,
그 값이 90초보다 오래된 주기는 `primary_unverified`로 남는다. 둘 다 대체 계정을 그대로 쓴다. 기준을 넘은 계정은
조회 간격이 길어(최대 540초) 두 이유가 번갈아 보일 수 있다(2026-12-07 16:27~17:00 실제 기록).

서버가 알려준 초기화 시각을 파일에 저장한다. 시각이 지났다는 이유만으로 사용량을
0%로 바꾸지 않는다. 최신 사용량이 실제로 확인되어야 복귀한다.
누락된 사용률은 0%로 보지 않는다. 이름을 모르는 한도도 사용률이 오면
함께 검사하고 그 이름을 `runtime.json`의 `unrecognized_quota_windows`에 남긴다. 5시간 한도(`five_hour`)가
없는 주간 전용 계정도 확인된 사용량으로 본다. 주간 한도(`seven_day`)가 없는 응답은 확인되지 않은 것으로 본다.

한 모델에만 걸린 주간 한도(옛 `seven_day_opus`, `seven_day_sonnet`과 scope에 모델만 있는 `weekly_scoped`
한도. 예: Fable 전용 주간 한도)는 그 모델이 Claude Code 기본 모델일 때만 검사한다. 기본 모델은
`config_home`의 `settings.json`에 있는 `model`이다. 기본 모델이 `opus`면 Fable 전용 한도가 100%여도 그 한도
때문에 계정을 넘기지 않는다. 기본 모델을 알 수 없으면(설정 없음, `default`, `best`, `opusplan`) 모델 전용
한도를 모두 검사한다. 모델 이름은 Claude Code 2.1.337이 아는 `sonnet`, `opus`, `haiku`, `fable`, `mythos`만
알아본다. 이름을 모르는 `seven_day_*` 한도와 형식을 모르는 id나 표시 이름(예: `Opus 5.5`)이 붙은 한도도
검사한다. 검사하지 않는 한도도 `runtime.json`에 `binding: false`로 남는다.

Claude Code 2.1.337의 `/model`은 고른 모델을 이 `model`에 저장한다(「saved as your default for new sessions」).
그래서 한 세션에서 `/model`로 Fable을 고르면 다음 조회부터 Fable 전용 한도를 검사하고, 그 한도가 찬 계정이면
모든 세션이 함께 다른 계정으로 옮겨진다. `/model`에서 이번 세션에만 쓰도록 고른 모델과 `--model`로 띄운 세션의
모델은 전환기가 모른다. 기본 모델을 바꾸면 계정마다 그 계정을 새로 읽을 때부터 반영된다. 쉬는 계정은 지난
조회를 그대로 두는 동안(아래 쉬는 계정 조회 규칙) 옛 판단을 쓰므로, 그 조회가 540초를 넘긴 뒤의 첫 조회까지
늦어질 수 있다. 대시보드의 「지금 확인」은 바로 다시 읽게 한다. `settings.json`을 JSON으로 읽지 못하면 그 주기는
다른 조회 오류처럼 멈추고 다음 조회에서 이어 간다.

조회 간격은 지금 쓰는 계정이 검사하는 한도 가운데 가장 높은 사용률이 기준에서 얼마나 떨어져
있는지로 정한다(계단과 가장 긴 간격은 [공용 코드 문서](switchcore/README.md)). 가장 짧은
간격은 설정 `poll_seconds`(60초)다. 사용률 API는 조회의 절반가량에 HTTP 429로 답했기
때문이다(2026-11-13). 조회가 실패하면 마지막 사용률로 간격을 정한다. 계정 고정이 확인됐거나
초기화 전에는 어떤 조회도 결정을 바꿀 수 없으면 가장 긴 간격으로 조회한다. 지금 계정이 기준 이상이고
다른 계정은 100%이거나 잠겼거나 재로그인을 기다리는 경우다. 다른 계정이 기준 이상이어도 100% 미만이면
짧은 간격을 유지한다. 지금 계정이 막히면 바로 그 계정으로 넘기기 위해서다. 검사하는 한도가 그보다 먼저
초기화되면 그 직후 재조회한다. 그런 한도의 초기화 시각이 지났는데 그 뒤로 읽지 못했으면 이른 재조회를 한 번만
부른다. 그 뒤에는 보통 간격을 따른다. 같은 주기의 검증된 대상 사용률을
재사용하므로 전환 직전 같은 사용률 API를 중복 호출하지 않는다. 절전이나 재시작 후에도 저장한
초기화 시각을 사용한다. macOS 인증 캐시를 고려해 교체 뒤 45초 동안 재교체와
나간 계정의 토큰 갱신을 보류한다. 두 계정의 5시간·주간 한도 모두 같은 90%
기준을 적용한다. 90%는 엄격한 사용 상한이 아니며, 여러 세션의 요청과 캐시
반영 지연 때문에 실제 한도 오류가 먼저 발생할 수 있다.

조회가 401이 아닌 이유로 실패하면 그 계정의 그 조회는 서버가 준 `Retry-After`만큼 쉰다. 30초보다
짧으면 30초이고 값이 없거나 응답 자체가 없으면 60초다. 기한은 응답을 받은 시각부터 벽시계로 센다.
같은 계정의 같은 조회에 429가 이어지면 그 조회 간격을 `poll_seconds`의 2배씩 늘린다(60초면 120초,
240초, 480초, 그 뒤 540초). 한 토큰을 60초 간격으로 읽으면 200과 429가 번갈아 왔고 120초 간격은
통과했기 때문이다(2026-11-30: 210번 중 104번이 429). 429 없이 10분이 지날 때마다 한 단계씩 줄인다.
429가 난 주기의 다음 대기에는 0~10%를 무작위로 더한다. `api_backoff.json`에는 계정과 작업별 기한,
기한을 정한 시각(`<작업>_since`), 이어진 429 횟수(`<작업>_429s`)와 마지막 429 시각(`<작업>_429_at`)이
남는다. 시계를 기한을 정한 시각보다 앞으로 되돌리면 그 기한은 무시한다. 마지막 429 시각보다 앞으로
되돌리면 이어진 429 횟수도 무시하고 다음 429부터 다시 센다. 두 계정이 모두 기한을
기다리면 가장 이른 기한까지 조회하지 않는다.

한 주기의 연이은 조회는 30초 안에 쓴 HTTPS 연결을 다시 쓴다. 서버가 그 연결을 닫았으면 새 연결로
한 번 더 보내고 실패로 세지 않는다. 토큰 갱신은 늘 새 연결로 보낸다.

쉬는 계정은 결정에 필요할 때만 읽는다. 지난 조회가 540초 안이고 그 뒤 초기화된 한도가 없으며
「지금 확인」 요청이 그 뒤에 오지 않았고 그 값으로도 규칙이 그 계정으로 옮기지 않으면 지난 조회를
그대로 둔다. 대시보드 요청을 처리하는 주기와 지금 로그인을 확인하지 못한 주기에는 늘 읽는다.

서비스는 다음 조회까지 단조 시계와 벽시계 가운데 먼저 닿는 쪽까지 기다린다. 단조 시계는 Mac이
잠든 동안 멈추기 때문이다. 잠에서 깨면 바로 조회한다. 뚜껑을 닫은 채 잠깐 깬 다크 웨이크(`pmset`에
Graphics 없음)면 완전히 깰 때까지 미룬다. 깨어남과 다크 웨이크의 끝, 종료 신호는 10초 안에 알아챈다.
조회하는 동안 잠들었으면 그 주기는 결정하지 않고(`slept_during_poll`) 깬 뒤 다시 조회한다. 대시보드
요청은 다크 웨이크에도 조회를 시작한다. 이때도 쉬는 계정의 토큰 갱신과 계정 교체는 완전히 깰 때까지
미룬다(`waiting_for_full_wake`).

전환 규칙(`policy`)과 재시작 도우미의 터미널(`terminal`)은 설정 파일의 이름으로 바꿀 수
있다. 고를 수 있는 이름과 새 구현을 더하는 법은 [공용 코드 문서](switchcore/README.md)에 있다.

## 인증과 복구

- 일반 실행에서는 macOS 확인창을 금지한다. `authorize`와 `migrate-vault-security`만 명시적으로 허용한다.
- 기본 계정의 OAuth와 계정 메타데이터만 교체한다. 대화 파일과 프로젝트,
  기존 설정, MCP 로그인은 교체하지 않는다.
  매 조회 때 인증정보 전체가 같은 백업은 다시 쓰지 않으며 갱신 토큰만 바뀌어도 저장한다.
  전환 복구는 원래 전환 시각으로 세션 재시작 신호까지 기록한 뒤 journal을 삭제한다.
  journal은 담는 로그인마다 `__transaction__.<이름>` 항목에 따로 쓰고 머리 항목 `__transaction__`에는
  나머지 값과 그 이름만 둔다. 항목마다 보관본 하나 크기라 `security` 항목에 쓸 때도 `security -i` 표준
  입력(4032자 이하)으로 넘어가 토큰이 프로세스 목록에 오르지 않는다.
- 기본 Claude 항목(`Claude Code-credentials`)은 `/usr/bin/security`로만 읽고 쓴다.
  쓰기는 Claude Code 2.1.323과 같은 명령 `add-generic-password -U -a … -s
  "Claude Code-credentials" -X <hex>`이다. 명령이 4032자 이하면 `security -i`
  표준 입력으로, 넘으면 Claude Code처럼 인자로 넘긴다. MCP 연동 인증이 든 로그인은
  약 12KB라 인자로 넘어가며, `security`가 끝날 때까지 프로세스 목록에 보인다
  (Claude Code 자신의 갱신과 같은 노출). 평문 파일에는 저장하지 않는다.
- 다른 실행 파일로 쓰면 그 항목의 파티션 목록이 그 실행 파일 것으로 바뀐다.
  Claude Code는 `security`(`apple-tool:`)로 읽으므로 모든 세션이 읽을 때마다
  승인창을 띄운다. 2026-11-13 11:23 `/usr/bin/ruby`로 쓴 뒤 목록에 `apple:`만
  남아 승인창이 쏟아졌다(securityd 로그 「ACL partition mismatch: client apple-tool:」).
- 로그인 항목 읽기나 쓰기가 실패하면 `halt`를 남기고 그 뒤로는 로그인 항목과 계정 보관본을 읽지 않는다.
  현재 로그인 조회가 5초를 넘겼을 때는 `pgrep -x SecurityAgent`가 프로세스 없음으로 답하면
  `blocked`를 기록하고 다음 주기에 다시 읽는다. 승인창이 떠 있을 수 있는 경우와 접근 거부,
  보관본 읽기와 쓰기 직후의 검증에는 이 예외를 적용하지 않는다.
  호환성 검사는 실행 파일의 인증 구조나 잠금 표식이 달라졌거나 옛 설정 구조(`~/.claude/.config.json`)면 늘
  halt한다. 그 밖에는 Claude Code로 로그인을 읽는 `auth status`가 실패 종료 코드나 시간 초과(5초)로 끝나고, 그
  직후 키체인 승인창을 그리는 SecurityAgent가 떠 있을 때(`pgrep -x SecurityAgent`)만 halt한다. Claude Code
  2.1.335는 승인창에 막힌 로그인 읽기를 2초 뒤 포기하고 로그아웃으로 보아 `auth status`를 종료 코드 1로 끝낸다.
  현재 로그인 조회 시간 초과나 호환성 검사 중 위 실패가 발생한 뒤 `pgrep`이 답하지 못하면
  `halt.json`에 `prompt_check_pending: true`를 남긴다. 서비스는 재시작 후에도 60초마다
  승인창 유무만 다시 확인한다. SecurityAgent가 없다고 확인되면 같은 주기에 조회를 재개한다.
  떠 있다고 확인되면 수동 재개를 기다린다. 기존 정지 기록은 자동으로 풀지 않는다.
  관측 계획 중이면 측정은 승인창 없는 읽기로 지금 로그인만
  읽고 나머지 계정은 `writer_halted`로 남긴다. `security find-generic-password`가 승인창 없이 되는지 확인한 뒤
  `resume`으로 푼다. `migrate-vault-security`로 옮긴 보관본은 `security`가 오류로 끝나거나 시간을 넘긴 것도 승인창일
  수 있어 halt한다(오류 예: `Saved login of <이름> read failed: status=…`).
  승인창과 무관한 실패는 halt하지 않고 다음 주기에 다시 읽는다. 로그인 항목이 없거나(`security` 종료 코드 44)
  JSON 객체가 아닌 경우, `security`를 실행하지 못했거나 키체인이 잠긴 경우, 옛 저장소(Security.framework, 승인창 없는
  읽기)의 계정 보관본을 읽지 못한 경우, 그 밖의 호환성 검사 실패(SecurityAgent 없이 실패한 `auth status`, `--version`이나
  실행 파일 읽기의 실패 등), 다크 웨이크에서 실패한 경우다. 호환성 검사가 이렇게 실패하면 서비스는 blocked로 남고
  다음 주기의 검사가 통과하면 `resume` 없이 이어 간다. 실패한 단계(`version`, `binary`, `auth_status`)와 이유는
  `service.log`, `switcher_health.json`, `runtime.json`의 `blocked_reason`(halt했으면 `halt.json`에도)에 남는다.
  예: `Installed Claude credential compatibility check failed: step=auth_status error=CalledProcessError status=1`.
  시간 초과면 `timeout_seconds=5`가 붙는다.
  다크 웨이크에서는 승인창이 뜨지 않는다. 2026-11-14 14:37
  뚜껑을 닫은 채 깬 지 1초 만에 돈 호환성 검사가 실패해 서비스가 하루 동안 멈췄다. 2026-12-03 09:42에는 재부팅 직후
  새 Claude Code의 첫 검사가 SecurityAgent 없이 실패했는데 halt해 5시간 동안 계정을 넘기지 못했다.
- 전환 중 검증에 실패하면 암호화된 복구 기록을 남기고 다음 주기에 일관성을
  복원한다. 임시 Keychain 항목을 만드는 테스트는 주기 실행에서 수행하지 않는다.
- 교체 직전 Claude가 갱신한 최신 인증을 다시 보관한다. 쉬고 있는 계정의
  access token은 필요할 때 갱신하고, 갱신된 refresh token을 먼저 Keychain에 보존한다.
  갱신 요청은 Claude 잠금을 놓은 채 보낸다. 요청을 보내기 전인 연결 단계(이름 해석, 연결 거부나 시간 초과,
  TLS 핸드셰이크)에서 실패하면 토큰은 그대로이므로 60초 뒤 다시 갱신한다. 요청을 보낸 뒤 응답을 잃으면 서버가
  토큰을 바꿨을 수 있어 그 계정을 재로그인이 필요한 계정(`reauthentication_required`)으로 표시한다.
- Claude Code 2.1.332는 갱신 토큰을 거절당하면 지금 로그인의 토큰을 비운다. 서비스는 이것을
  `login_empty`로 기록하고 재로그인이 필요한 계정(`reauthentication_required`)으로 표시한다. 비워진
  로그인은 보관본을 덮지 않는다. 다른 계정에 여유가 있고 비워진 계정에 고정하지 않았으면 다른 계정의
  보관본을 바꿔 넣는다. 서버가 지금 로그인을 401로 거절하고 그 로그인이 보관본과 같을 때도 같다.
- 지금 로그인의 access token이 만료됐거나 2분 안에 만료되면(`expiresAt`) 그 토큰으로 신원 확인과
  사용량 조회를 보내지 않고 `active_token_needs_native_refresh`로 남긴다. Claude Code가 다음 요청에서
  스스로 갱신하므로 만료된 토큰이 받는 401은 다른 계정으로 넘길 근거가 아니다.
- 토큰 소유 이메일·계정 UUID·조직을 서버에서 확인한다. 같은 토큰의 동일 신원은
  메모리에 재사용하며 토큰이나 계정 메타데이터가 바뀌면 다시 확인한다. 이메일은 주소 전체를
  대소문자 없이 비교한다.
- Claude의 `.oauth_refresh.lock`, 기존 프로필 `.lock`(`~/.claude.lock`), 전역 설정 `.lock`(`~/.claude.json.lock`)
  순서로 잠금을 잡는다. 로그인을 쓸 때는 Claude Code 2.1.333과 같은 방식으로
  `~/.claude/` 아래에 `.storage-write.lock` 디렉터리를 만들고 로그인 저장소 갱신이 끝나면 지운다.
  뒤 잠금이 바쁘면 앞 잠금을 놓고 5밀리초부터 0.1초까지 늘린 간격으로 다시 잡는다(최대 5초). 그래도 바쁘면
  `Claude is busy: lock=<이름>`으로 끝나고 서비스는 60초 뒤 다시 본다.
  벽시계로 60초 넘게 아무도 만지지 않은 잠금은 주인이 죽은 것으로 보고 Claude Code처럼 디렉터리를 지운 뒤 다시
  잡는다. Claude Code 2.1.330~2.1.333은 쥔 잠금을 5초(`.storage-write.lock`은 7.5초)마다 만지고,
  `.oauth_refresh.lock`과 `~/.claude.lock`은 60초, `.storage-write.lock`은 15초, `~/.claude.json.lock`은 10초 넘게
  만지지 않은 잠금을 스스로 넘겨받는다. 60초는 그 가운데 가장 길어 Claude 세션이 넘겨받지 않을 잠금은 넘겨받지
  않는다. 잠자는 동안에는 주인이 잠금을 만지지 못해 깬 직후에는 살아 있는 주인의 잠금도 오래돼 보인다. 그래서 같은
  모습(inode, 생성 시각, 수정 시각)을 깨어 있는 동안만 가는 단조 시계로 15초 이상 떨어져 두 번 본 뒤에만
  넘겨받는다. 그 사이 주인이 잠금을 만지면 바쁜 잠금으로 본다. 넘겨받을 때를 기다리는 동안은 5초 제한을 넘겨서도
  기다리므로, 주인이 죽어 남은 잠금은 잠금 잡기를 최대 15초 늦출 뿐 실패시키지 않는다. switcher가 남긴
  잠금은 별도 소유 기록의 디렉터리 식별자가 일치하고 커널 잠금이 해제된 경우에만 회수한다.
  주기는 잠금 안에서 로그인 항목과 `~/.claude.json` 바이트만 읽고 해석과 보관본 비교는 잠금을 놓은 뒤 한다.
  보관본이 다를 때만 잠금을 다시 잡아 같은 로그인인지 다시 읽고 저장한다.
- 교체 전 Keychain에 복구 기록을 남긴다. 설정 저장 실패 시 원래 인증으로
  복원하고, 프로세스 종료로 중간에 끊겼으면 다음 적용 실행에서 일관성을 복원한다.
  중간에 새 로그인이 생겨 어느 계정인지 확정할 수 없으면 덮어쓰지 않고 멈춘다.
- Anthropic 고정 HTTPS 주소의 인증·프로필·사용량만 호출한다. 프록시 환경변수와
  리다이렉트를 따르지 않으며 모델 추론 요청은 보내지 않는다.

등록된 인증은 Keychain 서비스 `local.mac-setup.claude-account-switcher`에 저장한다.
`migrate-vault-security`로 옮긴 뒤에는 `/usr/bin/security`가 만든
`local.mac-setup.claude-account-switcher.security` 항목에 저장한다(「운용」의 「Homebrew Python」).
공개 코드에는 인증을 저장하지 않는다. `private/claude/account-switcher/`에는 이메일,
사용량, 초기화 시각, 오류 종류만 저장하며 디렉터리는 `0700`, 파일은 `0600`이다.
JSON 객체가 아닌 상태 파일은 오류에 그 파일 이름을 보인다. 서비스는 그 파일을 `<이름>.json.corrupt`로
옮기고 다음 주기에 새로 시작한다. `config.json`과 `roster.json`은 사용자가 고치도록 그대로 둔다.
`roster.json`이 깨지면 서비스는 그 이름을 이유로 막혔다가(blocked) 고치면 이어 간다. 깨진 `halt.json`도
그대로 두고 멈춤으로 읽는다. `resume`은 읽지 못하는 `halt.json`도 푼다. 전환 기록이나
영수증처럼 다음 저장이 통째로 바꾸는 기록은 깨져 있으면 기록이 없는 것으로 읽는다.

이전 버전에서 상태 폴더를 이미 옮겼다면 `switcher.py --state-dir NEW migrate-vault --from-state-dir OLD`로 기존 Keychain 저장소를 다시 연결한다. 옛 폴더가 `security` 항목을 쓰고 있었으면 그 `vault_store.json`도 함께 가져온다. 갱신 결과를 확정할 수 없는 계정은 재인증이 필요하다고 표시한다.

## 운용

대시보드의 ID 변경은 상태 디렉터리 `preference.json`에 `preferred`(등록된 이메일)와
`requested_at`, `immediate: true`를 기록한다. 서비스는 대기 중에도 상태 폴더의 파일이 바뀌면
곧바로 깨어나(kqueue) 요청 변경을 확인한다.
수동 선택은 캐시 안정화 시간을 기다리지 않고 로그인을 교체한다. 한도 확인·잠금·복구는
유지한다. 이미 열린 Claude 세션은 재시작해야 새 로그인을 읽으며 기존 재시작 훅도 유지한다.
대시보드는 전환기가 선택한 로그인을 확인한 뒤 완료를 표시한다. 기본 우선 계정은
기존 `primary`다. 처리한 요청 시각은 `runtime.json`의 `preference_at`에 기록한다.
이메일은 대소문자를 가리지 않는다. 설정의 두 계정이 아닌 `preferred`는 받지 않고 이전 선택을 이어
간다. 앞선 선택이 없으면 자동 규칙을 쓴다. 그 요청의 `preferred`와 `requested_at`은 `runtime.json`의
`preference_error`에 남는다. 처리하지 못한 요청이 있을 때 조회 제한 기한을 기다리는 계정이 있으면
다음 조회를 가장 이른 기한 직후로 당긴다. 대시보드는 전환을 45초 기다린다.
Keychain 문제로 중단된 서비스는 요청을 받아도 자동으로 중단 상태를 해제하지 않는다.

대시보드의 「지금 확인」은 상태 디렉터리 `usage_request.json`에 `requested_at`을 기록한다.
Claude의 Stop 또는 StopFailure 훅도 한도 오류를 감지하면 같은 요청을 보낸다.
마지막 요청 후 60초 안에 여러 세션이 한도에 걸려도 중복 요청하지 않는다.
전환기는 조회 결과에 기존 선택 규칙을 적용한다. 다만 한도 오류가 알려 준 한도는 조회값이 100% 미만이어도 다 쓴
것으로 본다. 감시 프로세스가 1분마다 멈춘 세션의 마지막 오류에서 한도 종류와 초기화 시각(`quotaLimits`)을
`limit_rejections.json`에 남기고, 새 오류면 조회를 한 번 더 요청한다. 전환기는 종류와 초기화 시각이 같은 한도를 막힌
것(`blocked`)으로 읽어, 다른 계정이나 지난 주의 오류로는 막지 않는다. 같은 한도의 사용률이 지난 조회보다 내려가면 서비스
제공자가 일찍 초기화한 것이므로 `early_resets.json`에 그 시각을 남기고 그 전 오류는 세지 않는다(2026-12-24 회사 주간 한도:
02:55 오류, 13:19 다시 여유, 초기화 시각은 그대로).
서비스는 같은 방식으로 깨어나 마지막 확인을 시작한 뒤에 온 요청을 보면 대기를 끝내고 두 계정
한도를 바로 읽는다. 중단 상태, 서버가 정한 재시도 시각(`retry_after`), 계정별 조회 제한
(`api_backoff.json`)은 그대로 지킨다. 대시보드는 `runtime.json`의 `sampled_at`이 요청 시각
뒤로 바뀌기를 기다린 뒤 그 기록을 읽는다.

서비스는 주기마다 결과를 `runtime.json`에 쓴다. `reason`은 결정 이유이고 `switched`는 그 주기에
교체했는지다. `errors`에는 계정별 오류 코드가 남는다.

| 오류 코드 | 뜻 |
|---|---|
| `http_<상태>` | 서버가 그 HTTP 상태로 답함 |
| `metadata_unavailable` | 서버 응답 없음 |
| `backoff_wait` | 서버가 정한 조회 제한 기한 전이라 보내지 않은 조회 |
| `schema_changed` | 이 코드가 읽지 못하는 응답 형식. 코드를 고칠 때까지 `switcher_health.json`이 blocked |
| `login_empty` | Claude Code가 비운 지금 로그인 |
| `active_token_needs_native_refresh` | 지금 로그인의 토큰이 만료됐거나 2분 안에 만료돼 조회하지 않음. Claude Code가 다음 요청에서 갱신 |
| `inactive_token_needs_refresh` | 쉬는 계정의 토큰 갱신을 미룸. 교체 뒤 캐시 대기, 다크 웨이크, 저절로 풀리는 갱신 충돌과 Claude 잠금 대기 포함 |
| `writer_halted` | halt 중이라 측정이 읽지 않은 계정(측정 기록에만 남음) |
| `saved_credential_unavailable` | 계정 보관본을 읽지 못함 |
| `not_enrolled` | 등록하지 않은 계정 |
| `authentication_needs_attention` | 손으로 고칠 인증 문제(보관본 신원 불일치, refresh token 없음 등) |

`login_expires_soon`에는 로그인의 refresh token 절대 만료(`refreshTokenExpiresAt`, Claude Code
2.1.333)가 사흘 안인 계정과 그 시각이 남는다. 그 전에 그 계정으로 다시 로그인한다. 서비스 상태는
`switcher_health.json`에 남는다. 정상(running)이면 내용이 바뀌거나 1시간이 지날 때 쓴다. halted와
blocked면 주기마다 쓰며 halt를 거는 주기도 halted로 쓴다.

halt나 같은 오류의 반복(blocked)으로 조회가 멈추면 서비스는 `runtime.json`에 `blocked_reason`,
`blocked_since`, `observed_at`을 써 대시보드가 원인을 보이게 한다. 원인이 새로 생기거나 바뀌면 macOS
알림을 한 번 띄운다. 알림에는 할 일이 붙는다. `halted:`로 시작하면 원인을 고친 뒤 `resume`한다.
`SecurityAgent check pending`이면 승인창 확인을 자동으로 다시 시도한다.
원인이 풀리면 두 값을 지우고 `service.log`에 `resolved`와
`lasted_seconds`를 남긴다. `service.log`의 모든 줄에는 `observed_at`이 있고 주기 결과는 바뀔 때만
한 줄 남는다. `once`처럼 손으로 돌린 실행은 알리지 않고 `blocked_reason`도 남기지 않는다.

잠자기, 연결 끊김이나 요청 시간 초과로 응답이 끊긴 턴은 이어서 하게 한다. Claude Code는 이런 턴 끝에
`apiError`가 `computer_slept`, `connection_failed`, `no_response`, `request_timeout`,
`stream_idle_timeout`인 오류 항목을 남긴다. 2.1.333은 연결 층이 알린 시간 초과에 `apiError` 없이
「Request timed out」 문장만 남기므로 이것도 끊김으로 본다. StopFailure 훅은 이 항목이 기록되기 전에
돌기도 해서(2026-11-24 시험: 네 번 모두) 훅 입력의 `error`로 가린다. 다시 보내면 넘어갈 수 있는
`server_error`(잠자기와 연결 끊김), `authentication_failed`(로그인 만료), `unknown`이거나 `error`가
없을 때만 `--resume` 도우미를 띄운다. `invalid_request`(긴 프롬프트, 이미지 오류), 결제와 모델 오류는
다시 보내도 같은 오류라 띄우지 않는다(2026-11-25~30 이어하기 도우미 25개 중 19개가 이어 갈 오류 항목을
찾지 못했다). 다만 `invalid_request` 가운데 2.1.333이 갱신한 로그인을 키체인에 저장하지 못해 끝낸 턴(메시지에
「can't save to the Keychain」)과 세션을 시작한 계정과 로그인이 달라 보내지 못한 턴(아래 「세션을 시작한
계정」 문단)은 띄운다. 한도 멈춤은 재시작 도우미가 맡는다(아래 「한도 멈춤 판정」).
도우미는 30초 뒤 기록을 보고,
위 오류이며 Mac이 완전히 깨어 있고(뚜껑을 닫은 채 잠깐 깬 상태가 아님) 세션이 응답 중이 아니며
입력창이 비었을 때 이어하기 문구(`RESUME_PROMPT`)를 한 번 넣는다. `pmset`이 전원 상태를 알려 주지 않으면
마지막으로 깬 뒤 그 상태가 깨어 있는 시간으로 60초 이어질 때부터 깨어 있다고 본다. 다크 웨이크는 2~45초라
그동안은 기다린다. 연결이 끊겨 멈춘 턴(`connection_failed`, 예: ENOTFOUND)은 Claude API 주소
(`api.anthropic.com:443`)에 TCP 연결이 열릴 때까지 넣지 않는다. 네트워크가 없을 때 넣으면 Claude Code의 재시도
끝에 같은 오류로 끝나 횟수만 쓴다(2026-12-17 19:34~19:50 세 번을 모두 쓰고 포기했다). 오류 뒤 입력창에 흐리게 뜨는
「Resend your message to try again」(2.1.351까지), 「Send a message to try again」(2.1.352) 같은 안내는 대소문자와
관계없이 빈 입력창으로 본다. 마지막 정상 응답 뒤로 3번, 정상으로 끝난 턴 뒤로 모두 10번까지만
넣고, 횟수는 기록에 남은 이어하기 문구로 센다. 재시작과 달리 문구는 백그라운드 작업을 끊지 않아 그
작업을 기다리지 않는다. 한도 오류와 크레딧 오류에는 넣지 않는다. 기록의 마지막 항목이 이어 가지
않는 API 오류면 `resume_skipped:<종류>`로 끝낸다. 결과는 `session-restarts.log`에
`resumed`, `resume_gave_up`, `resume_superseded`, `resume_not_ready`, `resume_skipped:<종류>`로 남는다.

로그인 만료로 끊긴 턴도 같은 방식으로 이어서 하게 한다. Claude Code 2.1.332는 갱신 토큰을 거절당하면
저장된 로그인(`Claude Code-credentials`)의 토큰을 비우고 턴을 `error`가 `authentication_failed`인
「Login expired · Please run /login」 항목으로 끝낸다. 빈 로그인으로는 다시 보내도 같은 오류라서, 도우미는
위 조건에 더해 저장된 로그인에 접근 토큰이 다시 생길 때까지 기다린 뒤 넣는다. 어느 세션에서든
`/login`하거나 서비스가 비워진 로그인을 다른 계정의 보관본으로 바꿔 넣으면(「인증과 복구」) 토큰이 생긴다.
끊긴 그 세션에서 직접 `/login`해도 로컬 명령은 판단에서 빼므로 로그인이 저장되면 이어하기 문구를 넣는다.
새 로그인이 저장되면 다시 보낸 요청은 그 로그인을 읽는다(2026-12-01 10:21: 전날 20:28에 멈춘 세션이
다시 보낸 뒤 응답). 2026-11-30 20:28 사고에서는 사용자가 20:48에 한 세션에서 `/login`했지만 이 처리가
없어 다른 두 세션이 다음 날 아침까지 멈춰 있었다. 2.1.333이 갱신한 로그인을 키체인에 저장하지 못해 끝낸
턴(`apiError` `oauth_refresh_store_refused`, 「can't save to the Keychain」)도 같은 조건을 기다린다. 잠긴
키체인은 `security`가 암호를 물을 것이라 로그인이 없는 것으로 본다. 로그인이 없다고 본 뒤에는 키체인 파일
(`~/Library/Keychains/login.keychain-db`)이 바뀌었거나 10분이 지났을 때만 다시 읽는다.

세션을 시작한 계정과 저장된 로그인이 달라 보내지 못한 턴도 이어서 하게 한다. Claude Code 2.1.337~2.1.341은
세션마다 시작한 계정을 대화 기록의 `session-owner` 항목에 남긴다. 전환으로 저장된 로그인이 다른 계정이 되면 그
세션의 다음 요청은 아무것도 보내지 않고 `apiError`가 `stored_login_refused`인 「This session belongs to another
account, so nothing was sent.」 항목으로 끝난다(StopFailure의 `error`는 `invalid_request`). 같은 `apiError`라도
이 문장으로 시작하지 않는 거절(키체인을 읽지 못함 등)은 사용자에게 둔다. 이 세션은 요청을 보내려 하면 어느
계정으로 이어 갈지 묻는 창(「This session belongs to another account」, 등록 파일의 `waitingFor`가
`dialog open`)을 띄운다. 2026-12-10 03:02 회사 계정에서 개인 계정으로 바꿀 때 질문에 답을 기다리던 회사 계정
세션은 빈 입력창이 아니라 그때 재시작되지 않았다. 10:00에 사용자가 답하자 그 답이 이렇게 끝났고, 도우미가
`/restart`로 다시 띄운 2.1.341 프로세스는 시작하자마자 이 창을 띄우고 멈췄다. 같은 전환 때 빈 입력창이던 세션
4개는 03:02에 재시작됐고 그중 3개는 개인 계정으로 시작한 세션이었다. 도우미는 등록 파일이 이 창을 기다릴 때 화면을
읽어 「Continue, and don't ask again for <시작 계정> → <로그인 계정>」으로 초점을 한 줄씩 옮기고, 옮겨진
것을 화면에서 확인한 뒤 그 선택지에서만 Enter를 누른다(2026-12-10 사용자 결정). 2.1.341은 그 뒤 「Continuing this
conversation in a new account shares its history …」로 한 번 더 묻고 초점을 「Go Back」에 둔다. 도우미는 같은 잠금
안에서 위로 한 줄 옮겨 「Continue」에서 Enter를 누른다. 이것도 같은 결정의 일부다. 도우미가 고르는 창(이 두 창,
한도 선택창과 이어하기 선택창)은 창 제목 아래의 초점 줄이 하나이고 그 줄이 그 창의 선택지일 때만 그 창으로 읽는다. 세션 출력에 찍힌
창의 글자 아래에서 다른 창이 기다리면 아무 키도 넣지 않는다. 좁은 창이 선택지를 여러 줄로 접어 그리면 선택지마다
첫 줄로 찾는다. 그 뒤 Claude Code는 같은 방향의
계정 이동을 다시 묻지 않는다. 고르는 것은 재시작과 이어하기 도우미뿐이다. 기다림을 맡은 감시는 키를 넣지 않고 그
창이 뜬 세션의 도우미를 깨운다. 다른 선택지(Exit, Change login, Copy, Go Back)는 고르지 않는다. 그 선택지가 없는 창에는
아무 키도 넣지 않고 결과를 `resume_skipped:session_owner`(이어하기 도우미)나 `restart_refused:session_owner`(재시작
도우미)로 남긴 뒤 같은 멈춤에 도우미를 다시 띄우지 않는다. 창을 고른 뒤에는 위의 이어하기 문구나 재시작 뒤
이어하기 지시를 빈 입력창에 넣는다.

한도에 닿은 세션은 한도 선택창(「What do you want to do?」)을 띄운다. 이 레포 기록에서 이 창을 본 가장 이른 버전은
2.1.325(2026-11-16 11:35)이고, 2.1.341은 이 창을 띄운 동안 등록 파일의 `waitingFor`를 `dialog open`으로 둔다. 2026-12-10 15:00:03 개인 계정으로 바꾼 뒤 세 세션이 이 창에 멈춰 다시 뜨지 않았다. 두
세션은 백그라운드 에이전트를 기다리다 그 에이전트가 한도에 걸려 이 창이 떴다. 15:09에 「1. Stop and wait for limit
to reset」에서 Enter를 손으로 누르자 몇 초 안에 세 도우미가 모두 다시 띄우고 이어 갔다. 재시작 도우미는 이 창에서
「Stop and wait for limit to reset」만 고르고, 사용 크레딧(「Switch to usage credits」), 업그레이드,
「Wait here, then continue automatically」는 고르지 않는다(2026-12-10 사용자 규칙, 월 구독만 쓴다). 이어 가기는
도우미가 맡는다. 전환 뒤 재시작을 기다릴 때, 다시 띄운 뒤 시작 창을 확인할 때, 한도 멈춤을 재시작 없이 이어 가기를
기다릴 때만 고른다. 전환을 기다리는 동안, 끊긴 턴의 이어하기 도우미와 재시작 뒤 미룬 이어하기를 기다리는 동안에는 이
창을 사용자에게 둔다. 이 기다림들은 한도에 걸린 계정을 바꾸지 않아 창을 닫아도 이어 갈 수 없고, 전환 뒤 재시작을
기다리는 도우미(진행 중인 전환이 없으면 다음 전환의 도우미)가 이 창을 고른다. zsh 관리 실행기(`claude`, `cl`)로 연
세션은 전환 분배와 1분 점검이 건너뛰어 재시작 도우미가 없으므로, 전환 뒤 관리 실행기의 `/exit` 인계 확인이 도우미와 같은
규칙으로 계정 창, 확인 창과 이 창을 고른 뒤 입력창이 비기를 기다린다(2026-12-11). 고를 선택지가 없는 창을 만나면 그
인계에서는 더 고르지 않고 사용자에게 둔다. 감시도 고르는 기다림에서만 도우미를 깨운다. 초점이 이 창의 네 선택지(「Stop and wait」, 「Wait here」,
「Switch to usage credits」, 「Upgrade your plan」으로 시작) 중 하나에 있는데 「Stop and wait」로 시작하는 선택지가
없으면 아무 키도 넣지 않고 `restart_refused:limit_options`를 남긴다. 초점이 그 밖의 줄에 있는 창은 이 창으로 읽지 않아
키도 결과도 남기지 않는다. 같은 제목의 다른 창(체험 종료 등)이 있는지와 그 선택지는 화면으로 확인하지 않았다.

다시 띄운 긴 세션은 이어하기 선택창(「Resume from summary」, 「Resume full session as-is」, 「Don't ask again」)을 띄울 수
있다. 2026-12-27 16:36:34에 `/restart`한 2.1.358 세션이 1.9초 뒤 이 창을 띄우고 22분 멈췄는데, 도우미는 그 직전에
`restarted`를 남기고 끝났다. 재시작 도우미는 새 프로세스가 뜬 지 5초가 지나고 입력창이 보일 때까지 확인하며, 이 창에서는
「Resume full session as-is」만 고른다(2026-12-27 사용자 결정). 전체 대화를 이어 가므로 새 계정의 한도를 더 쓴다. 이 창은
안내 줄(「enter to confirm」) 없이 선택지로 끝나도 읽는다. 그 선택지가 없으면 `restart_refused:resume_choice`를, 도우미가
모르는 창이 120초 뒤에도 남으면 `restarted_dialog_open`을 남기고 사용자에게 둔다. 관리 실행기(`claude`, `cl`)가 직접 다시
띄운 세션의 이어하기 선택창은 다음 전환의 인계 확인 전까지 사용자에게 둔다.

두 창 모두 초점은 cmux `send-key`의 키 이름(`down`, `up`, `enter`)으로 한 키씩 옮긴다. 2026-12-10에 계정 창에서
손으로 확인한 방법이다(키마다 초점이 한 줄씩 옮겨졌고 Esc로 읽히지 않았다). 1.1.0~1.2.1이 보내던 화살표의 escape
문자열(`\x1b[B`)이 이 창에서 통하는지는 확인하지 않았다. 도우미는 키 하나를 누를 때마다 그 키가 한 일을 화면이 그릴
때까지 최대 30초(`UNDRAWN_SECONDS`) 동안 창의 키 잠금(`restart-input-<창>`)을 쥐고 기다린다. 그동안 그 도우미도 같은 창의
다른 도우미(재시작과 이어하기, 감시가 깨운 도우미)도 그 창에 키를 누르지 않고, 키를 누른 도우미는 기다림을 감시에 맡기지
않는다. Claude
Code는 키를 차례로 받되 늦게 그릴 수 있어, 아직 그려지지 않은 화면에 누른 두 번째 키는 첫 키가 그려진 뒤의 화면에 닿는다.
화살표면 초점이 고를 선택지를 지나친 뒤 Enter가 들어가 다른 선택지(사용 크레딧 등)를 고를 수 있고, 계정 창의 Enter면 확인
창의 「Go Back」을, 마지막 창의 Enter면 닫힌 창 아래 입력창의 초안을 보낼 수 있다(2026-12-10 리뷰: 가짜 cmux에서 키를 7초
늦게 그리게 해 재현). 잠금을 기다리던 도우미는 잠금을 얻은 뒤 세션이 아직 창을 띄웠는지 다시 본다. cmux가 제때 답하지
않은 키(`it may have been typed`)도 들어갔을 수 있어 누른 키로 보고 같은 방법으로 기다린다. 30초 안에 화면이 바뀌지
않으면 그 창을 사용자에게 둔 채 `<결과>:<창>:focus_unmoved`(화살표 뒤, `restart_refused:limit_options:focus_unmoved` 등)나
`<결과>:<창>:enter_undrawn`(Enter 뒤)을 남긴 뒤 같은 멈춤에 도우미를 다시 띄우지 않는다. 30초 넘게 그리지 못한 키 뒤에
같은 창의 다른 도우미가 잠금을 얻으면 그 도우미는 옛 화면에 키를 누를 수 있다.

이 창이 처음부터 뜨지 않게 전환기는 두 계정 사이에서 `~/.claude.json`의 `oauthAccount`를 바꿀 때(교체와
중단된 교체 복구) 같은 쓰기에서 `approvedAccountMoves`에 두 방향의 이동을 미리 기록한다(2026-12-10 사용자 결정).
「Continue, and don't ask again」을 고르면 Claude Code가 남기는 것과 같은 기록이다. 키는
`login:<시작 계정 accountUuid>:<그 organizationUuid>>login:<로그인 계정 accountUuid>:<그 organizationUuid>`이고 값은
`true`다(2.1.337 실행 파일에서 확인). 2026-12-10 2.1.341에서 회사 계정으로 시작한 대화 기록의 사본을 개인 계정 로그인으로
`--resume`했을 때 이 기록이 없으면 창이 떴고, 두 방향을 기록한 뒤에는 창 없이 보낸 요청에 답했다. 실행 중인 세션도
요청을 보낼 때마다 이 기록을 다시 읽는다. 같은 프로세스에서 기록을 지우고 보낸 다음 요청에는 창이 떴다. 개인 계정으로
시작한 세션이 회사 계정 로그인으로 가는 방향은 2026-12-10 14:22 전환기가 개인 계정에서 회사 계정으로 실제로 바꿀 때
확인했다. 두 방향이 기록된 상태에서 개인 계정으로 시작한 세션이 회사 계정 로그인으로 창이나 거절 없이 요청을 보내 답을
받았다. 실패한 교체를 되돌리는 쓰기와 등록하는 동안 등록 전 로그인을 되돌리는 쓰기(`enroll`이 새 계정을 보관한 뒤의
되돌리기와 등록 계정 밖의 로그인을 되돌리는 `restore-enrollment`)는 기록하지 않는다. 위의 창 고르기는 기록이 통하지
않을 때를 위해 남긴다.

```sh
python3 "$tool" status             # 저장된 상태만 확인
python3 "$tool" measure-status     # 주기별 토큰·한도 사용률 측정 결과
python3 "$tool" once               # 인증을 바꾸지 않는 사전 확인
python3 "$tool" once --apply       # 한 번 실제 판단·교체
python3 "$tool" run --apply        # 현재 터미널에서 계속 실행
python3 "$tool" resume             # 키체인 오류로 멈춘 halt 해제
python3 "$tool" service-uninstall  # 백그라운드 서비스 중지·제거
```

전환기 버전과 올리는 때, 반영 순서는 [switchcore/CHANGELOG.md](switchcore/CHANGELOG.md)에 있다. 서비스는 시작할 때
버전을 `service.log`와 시작 기록 `service_settings.json`의 `switcher_version`에 남기고, `status`가 그 시작 기록을 보인다.

동일 상태 디렉터리에서는 하나의 데몬만 실행한다. 서비스가 도는 동안 `migrate-vault`,
`migrate-vault-security`, `measure-once`는 서비스를 먼저 멈추라는 안내(`service-uninstall`, 끝나면
`service-install`)와 함께 거부된다. `authorize`, `capture`, `enroll`, `restore-enrollment`는 서비스
주기가 끝나기를 최대 30초 기다린다.

교체 뒤 새로 연 세션은 바로 새
계정을 쓴다. 이미 실행 중인 세션은 Claude Code 2.1.323이 들고 있는 토큰을 계속 쓰다가
그 토큰이 만료되거나 401이 난 다음 요청에서야 저장된 로그인을
다시 읽는다(2026-11-13 15:21 교체 뒤 실행 중 세션은 15:28에도 옛 계정 캐시를 읽었다).
사용 한도 오류는 다시 읽게 하지 않는다. 2026-11-30 Claude Code 2.1.332 세션은 12:21 교체 뒤
14:17 요청에서 옛 계정 5시간 한도에 걸렸고, 재시작 없이 넣은 14:32 요청도 같은 오류로 끝났다.

### Homebrew Python

서비스는 `service-install`을 실행한 Python으로, Stop 훅은 `settings.json`의 훅 명령이 적은 Python으로,
zsh 관리 실행기는 Homebrew의 `python@3.14`로 돈다(`mac/ai-cli-update.zsh`). 이 컴퓨터는 셋 다
`/opt/homebrew/opt/python@3.14/bin/python3.14`다. 이 Python이 지워지거나 바뀌면 전환기가 멈추므로 두 가지를 해 둔다.

1. 다른 formula의 의존성으로만 설치된 Python은 `brew autoremove`가 지울 수 있다. 지워지면 서비스,
   훅, 관리 실행기가 함께 멈춘다. `doctor`는 이런 Python을 `interpreters`에 보이고 1로 끝난다.
   직접 설치로 표시하면 풀린다(`brew help tab`). `install.sh`를 다시 실행해도 같은 표시를 한다.

   ```sh
   brew tab --installed-on-request python@3.14
   ```

2. 계정 보관본은 처음에 그것을 만든 Python만 승인창 없이 읽는다. Homebrew가 Python을 업그레이드하면
   실행 파일 서명(cdhash)이 바뀌어 서비스가 보관본을 읽지 못한다. 서비스는 halt하지 않고 blocked로
   멈추며 알림에 `migrate-vault-security`를 실행하라는 안내가 나온다. 보관본을 `/usr/bin/security`가
   만든 항목으로 한 번 옮기면 어느 Python이든 승인창 없이 읽는다. 서비스를 멈추고 서비스를 돌릴
   Python으로 옮긴 뒤 다시 설치한다.

   ```sh
   py=/opt/homebrew/opt/python@3.14/bin/python3.14  # 서비스를 돌릴 Python
   "$py" "$tool" service-uninstall
   "$py" "$tool" migrate-vault-security
   "$py" "$tool" service-install
   "$py" "$tool" doctor
   "$py" "$tool" status
   ```

   `migrate-vault-security`는 등록한 계정마다 옛 보관본을 찾았을 때만 `security` 항목으로 복사하고 상태
   폴더 `vault_store.json`에 `"store": "security"`를 남긴다. 그 뒤 서비스는
   `local.mac-setup.claude-account-switcher.security` 항목만 읽는다. 한 계정이라도 옛 보관본이 없으면 그
   계정을 알리고 아무것도 바꾸지 않는다. macOS가 옛 항목 읽기를 거부해도 아무것도 옮기지 않는다. 옛 항목은
   지우지 않는다. 보관본을 만든 Python으로 옮기면 승인창이 뜨지 않는다. 이미 업그레이드한 다른 Python이면
   항목마다 macOS 승인창이 뜰 수 있어 직접 실행하며 허용한다. 이미 옮겼으면 아무것도 하지 않는다.
   `install.sh`는 `brew bundle install --no-upgrade`로 패키지를 설치하므로 다시 실행해도 이미 있는 Python을
   올리지 않는다. 새로 설치하는 formula가 요구하는 의존성은 Homebrew가 올릴 수 있다.

   되돌리려면 서비스를 멈추고 `"$py" "$tool" migrate-vault-security --revert`를 실행한 뒤 다시 설치한다.
   그사이 서비스가 갱신한 `security` 항목을 옛 항목에 다시 쓰므로 등록한 계정마다 `security` 항목이
   있어야 한다. `doctor`와 `status`로 확인한 뒤에는 서비스를 멈추고 `migrate-vault-security --delete-old`로
   옛 항목을 지울 수 있다(선택). 옛 항목을 만든 Python이 아니면 여기서도 항목마다 승인창이 뜰 수 있다.
   지우지 못한 항목은 읽히지 않으며 키체인 접근 앱에서 `local.mac-setup.claude-account-switcher` 항목을
   지운다. 옛 항목을 지운 뒤에도 `--revert`는 된다.

### zsh에서 시작한 대화형 세션

셸 설정을 불러온 뒤 `claude` 또는 `cl`로 대화를 열면 관리 실행기가 기본 구독 계정의 교체 시각을 확인한다.
상태 폴더의 `config.json`이 없거나 읽을 수 없거나 `terminal` 값이 틀리면 관리 없이 원래 CLI로 바로 뜬다.
계정이 바뀌면 터미널에 인계 안내가 뜬다. cmux에서는 작업이 끝나고 입력창이 비었을 때
실행기가 `/exit`를 한 번 보내고 같은 터미널에서 `claude --resume <세션 ID>`로 같은 대화를 다시 연다.
화면을 확인할 수 없는 터미널에서는 사용자가 초안을 마친 뒤 `/exit`하면 이어진다.

진행 중이던 요청, 최신 오류 또는 아직 끝나지 않은 도구 작업이 있으면 복구 지시를 첫 메시지로 한 번 전달한다.
전환 뒤 새 메시지 없이 사용자가 직접 `/exit`한 대화는 전환 때 본 백그라운드 작업이 있으면 복구 지시를 보낸다. 종료를
판정할 때는 Claude 프로세스가 이미 거둬져 남은 작업을 프로세스로 볼 수 없고, 그사이 온 작업 알림은 Claude가 아직 답하지
않은 결과이기 때문이다.
쉬는 동안 압축된 대화나 끝난 턴 뒤에 로컬 명령을 돌린 대화는 그 앞의 마지막 턴으로 판단한다.
Claude에게 이전 결과를 확인하고 살아 있는 프로세스는 기다리며, 이어갈 수 없는 작업만 다시 실행하라고 요청한다.
정상 완료된 대화는 입력을 기다린다. 같은 대화를 여러 터미널에서 열었을 때도 전환 한 번에 복구 지시는 하나다.
아직 복원할 대화 기록이 없으면 첫 메시지가 저장될 때까지 기다린다.
복구 지시 기록(`resume_prompts.json`)이 깨져 어느 복구가 들어갔는지 알 수 없으면 복구 지시 없이 같은
대화를 다시 연다. 마지막 입력을 확인하라는 안내를 띄우고 기록은 새로 쓴다.

`--effort`, `--model`, `--permission-mode` 등 지원하는 시작 옵션은 재개할 때도 적용된다. 지키는 옵션은
Claude Code 2.1.333이 자기 재시작에서 지키는 옵션을 따르되 다른 로그인을 담을 수 있는 `--settings`
파일과 `--managed-settings`는 뺀다. 디버그 출력과 시작할 대화를 고르는 옵션(`--debug`, `--resume`,
`--continue`, `--fork-session`, `--from-pr`, `--teleport`, `--prompt-suggestions`)은 버린다. 여러 값을
받는 옵션에 같은 값이 다시 오면 한 번만 넘긴다. 2.1.333의 `/restart`가 재시작마다 `--allowed-tools`
규칙을 다시 붙여 2026-12-01에 같은 규칙 24개가 192개까지 늘었기 때문이다.
별도 인증 환경, 비대화형 명령, `--settings`나 `--worktree`처럼 시작 환경을 바꾸는 옵션, 뜻을 모르는
옵션(`-w`, `--bg` 등)이 있으면 원래 CLI에 직접 전달한다.
이미 열려 있던 셸에서는 다음 Claude를 열기 전에 `source ~/.oh-my-zsh/custom/ai-cli-update.zsh`로 실행기를 불러올 수 있다.

### 기존 cmux 세션의 턴 종료 훅

서비스는 계정 교체 시각을 기록한다. cmux 안에서 뜬 감시 프로세스 하나(아래)가 새 전환을 감지하면
전환 전에 시작한 기본 구독의 대화형 세션마다 재시작 도우미를 2초 간격으로 차례로 띄운다. 첫 메시지를
보내지 않아 대화 기록이 없는 세션도 옛 로그인을 들고 있어 포함한다. 2026-11-30 12:21 전환에서는 도우미
16개가 24초 안에 함께 ps, lsof, cmux를 돌리다 하나가 시간 초과로 끝났다. 이렇게 뜬 도우미는 세션
프로세스가 터미널 앞(foreground)에 있을 때만 입력한다. 새로 열린 창은 이미 선택한 계정으로 시작한다.
도우미는 완료한 턴을 다시 실행하지 않는다. 중단된 요청은 재시작 뒤에도 마지막 메시지가 같은지 확인하고 이어간다.
대화가 쉬는 동안 자동 압축이 쓴 요약과 사용자가 돌린 로컬 명령(`/mcp`, `/model`, `/login` 등)과 그 출력은
요청으로 보지 않고 그 앞 항목으로 판단한다. 한도 멈춤과 끊김 판정도 같아서 한도에 멈춘 뒤 `/login`이나
`/rate-limit-options`를 돌린 세션도 한도 멈춤으로 본다. 사용자가 Esc로 멈춘
턴은 이어 가지 않는다. 2026-11-28~30 이어하기 기록 9개 중 8개가 압축 요약 앞에서 이미 끝난 대화에 들어갔다.
관리 실행기를 거치지 않은 cmux 세션에서는
`Stop`과 `StopFailure` 훅이 원래 프로세스와 터미널을 확인하고 도우미를 띄운다.
도우미는 세션이 쉬고 자식 작업과 하위 에이전트가 끝났으며 입력창이 비었을 때 그 창에
`/restart`를 넣는다. 한도에 멈춘 세션은 상태와 관계없이 넣고, 멈춘 지 10분이 지나도 작업이
돌면 그 작업을 멈추고 다시 띄운다(아래 「작업 정지」). 입력창에 초안이 있으면
건드리지 않는다. 사용자가 초안을 보내 그 턴이 끝나면 훅이 다시 떠서 재시작한다.
한도에 멈췄고 이후 사용자 메시지가 없으면 다시 뜬 세션에 이어하기 지시(`CONTINUE_PROMPT`)를 넣는다.

- 작업 판정: 그 프로세스의 마지막 턴 끝에 Stop 훅이 받은 `background_tasks`(Claude Code 2.1.333)를
  먼저 본다. 여기에는 프로세스로 볼 수 없는 MCP 작업, 워크플로, 팀원, 원격 에이전트도 들어 있다. 이 보고가
  없으면(StopFailure 뒤나 이 프로세스의 첫 턴 끝 전) 아래처럼 프로세스로 본다. `/restart`가 백그라운드
  작업 때문에 거부됐으면 모델이 다시 답할 때까지 작업이 도는 것으로 본다.
  실행 중인 하위 에이전트는 작업이다. 자식 프로세스는 fd 0과 1을 libproc으로 읽어, 둘 다 소켓이나 파이프면
  Claude Code가 stdio로 이야기하는 자식(MCP 서버, 훅)으로 보고 그 밑까지 작업에서 뺀다. 그 밖의 자식과 fd를 읽지
  못한 자식은 작업이다. 이름은 보지 않는다. 이름으로 가리던 판정은 이름에 mcp가 없는 plugin `uv run` MCP 서버를
  작업으로 봐 2026-11-23에 모든 세션을 막았고, 12-01에 되살아나 실제 세션 11개를 모두 작업 중으로 봤다. Bash와
  Monitor 작업 셸과 그 셸이 exec한 명령은 fd 1에 작업 출력 파일이 있어 작업이다. `caffeinate`(그 밑의 자식은 본다)와
  끝났는데 거둬지지 않은 자식(`<defunct>`)은 작업이 아니다. 인자에 git 하위 명령 `fsmonitor--daemon`이 있는 자식도
  작업이 아니다. Claude Code가 세션 내내 두는 `git … fsmonitor--daemon run` 셸로, fd 1이 /dev/null이라 위 규칙으로는
  작업이 되어 그 세션이 전환 뒤 8시간 동안 다시 뜨지 않았다(2026-12-18). `/restart`는 같은 pid에서 exec하므로 그 전 이미지의
  자식은 끝나도 거두는 쪽이 없다(2026-11-27 한도에 멈춘 세션이 이것 때문에 하루 동안 기다렸다).
- 하위 에이전트: 대화 폴더의 `subagents/agent-<id>.meta.json`에 `finished: true`가 없고 세션
  프로세스가 시작된 뒤에 기록됐으면 실행 중이다. Claude Code는 끝나거나 실패하거나 멈춘 에이전트에
  이 표시를 남기고, `SendMessage`로 다시 깨우면 표시를 지운다. 하위 에이전트는 Claude 프로세스
  안에서 돌기 때문에 그 전에 기록된 에이전트는 이전 프로세스와 함께 끝난 것이다.
- 한도 멈춤 판정: 마지막 대화 항목이 한도 오류이거나, 정리 답 뒤 시스템 안내
  「Usage limit reached · …」이면 한도에 멈춘 것이다. 한도 오류는 `apiError`가 `usage_limit_reached`인
  API 오류다. Claude Code 2.1.333은 「You're out of usage credits」, 「Your org is out of usage」처럼
  문구가 달라도 이 값을 붙인다. 이 값이 없는 기록은 한도 문구로 가린다. StopFailure 훅은 훅 입력의
  `error`가 `rate_limit`인 것으로도 안다.
- 빈 입력창 판정: 테두리 사이의 빈 `❯` 줄 아래 화면 마지막 줄이 모드 표시줄이면 빈 입력창이다.
  그 사이에 붙는 작업 공간 이름과 한도 안내는 문구와 줄 수에 관계없이 본다. 모드 뒤에 붙는 상태
  항목(에이전트 수, 브랜치 PR, 백그라운드 셸 수)은 무엇이든 받고, 응답 중 표시(`esc to interrupt`)가
  있으면 빈 입력창으로 보지 않는다(2026-11-27 PR 브랜치 세션이 「· PR #번호」 때문에 멈췄다).
  기본 모드에서는 모드 표시 대신 「? for shortcuts」가 그 줄에 뜨고(2.1.333), 2.1.358은 그 앞에 「⏸ manual mode on」을 붙인다.
- 한도에 멈춘 뒤 빈 입력창의 상태줄이 깨지거나 한도 오류 줄에서 화면이 끝나면 도우미가 두 번 확인한 뒤
  `Ctrl+L`로 한 번 다시 그린다. 감시 중 새 한도 오류가 생겼으면 도우미를 깨워 같은 확인을 한다.
  같은 탭의 Claude가 터미널 앞에서 쉬고 초안과 선택창이 없으며 해당 키에 별도 설정이 없을 때만 다시 그린다.
  새 화면에서 빈 입력창을 확인해야 재시작이나 이어하기를 보낸다.
- `/restart` 거부: Claude Code 2.1.331부터 `/restart`는 프로세스가 새로 받은 feature flag를 들고
  있을 때만 열린다. 한도에 멈춘 세션은 그 값을 잃어 「Unknown command: /restart」로 거부했다
  (2026-11-26~27 세션 3개에서 30번). 2.1.333은 백그라운드 작업이 돌거나 Remote Control이 연결됐거나
  새 버전이 보류 중이거나 세션을 저장하지 못했을 때도 거부하고 그 문장을 대화 기록에 남긴다. 도우미는
  `/restart`를 넣고 최대 120초 동안 다시 뜨거나 거부가 남기를 기다린 뒤 이유대로 다룬다. 모르는 명령이거나
  아무 기록 없이 120초가 지나면 아래처럼 다시 띄운다. 백그라운드 작업이면 다른 작업처럼 끝나기를
  기다린다(`not_ready:background_work`). Remote Control과 그 밖의 거부는 사용자에게 두고
  `restart_refused:remote_control`, `restart_refused:other`를 남긴다. 거부한 그 프로세스에는 같은 전환
  동안 다시 넣지 않는다.
- 다시 띄우기: `/exit`로 나가고 세션을 띄운 zsh가 창을 되찾으면 그 프로세스의 argv(sysctl
  `KERN_PROCARGS2`)로 만든 `--resume` 명령을 넣는다. cmux가 붙인 인라인 `--settings` JSON은 그대로 넘기고
  나머지 옵션은 「zsh에서 시작한 대화형 세션」의 옵션 규칙을 따른다. cmux `claude` 래퍼가 넣은
  `CMUX_CLAUDE_HOOK_CMUX_BIN`과 `CMUX_AGENT_LAUNCH_*`는 `/usr/bin/env`로 넘기고 `CMUX_CLAUDE_PID`는
  `/bin/sh`가 새 프로세스 자신의 pid로 넣는다. 명령 앞에 zsh push-line(ESC q)을 붙여
  cmux `terminal.input` 한 요청으로 넣는다. 사용자가 셸에 쓰던 줄은 비켜 두었다가 명령이 끝나면 돌아온다
  (2026-12-01 cmux 0.64.22 시험 창). 명령은 공백으로 시작해 zsh `hist_ignore_space`가 기록 파일에 남기지
  않는다. bash와 sh는 그런 키가 없어 zsh에서 뜬 세션만 다시 띄운다.
  명령은 `/exit` 전에 상태 폴더 `relaunch-<키>.json`(0600 파일, `--mcp-config` 값도 담는다)에 `/exit`를 받을
  프로세스(pid, procStart, startedAt)와 함께 남긴다. 셸이 창을 잡은 것만으로는 넣지 않는다. job control 없이
  띄운 zsh는 Claude가 끝나는 중에도 창을 잡은 것으로 보이기 때문이다. 그 프로세스가 끝났을 때(등록 파일이
  사라졌거나 그 pid가 다른 프로세스가 됨) 셸이 창을 잡고 있으면 명령을 넣고 모두 3번까지 넣는다. 그 프로세스와
  pid나 startedAt이 다른 등록만 다시 뜬 세션으로 본다. `/exit` 뒤 120초가 지나도 그 프로세스가 돌면 `relaunch_failed:still_running`으로 끝나고
  다음 도우미가 재시작부터 다시 한다. 그 프로세스는 끝났는데 셸이 창을 되찾지 못하면
  `relaunch_failed:not_exited`, 넣은 명령으로 새 프로세스가
  등록되지 않으면 `relaunch_failed:not_registered`로 끝나고 다음 sweep이 이어받는다(2026-11-29 22:06
  cmux가 붙여 넣기를 확인하지 않아 도우미가 오류로 끝났다). 3번을 다 넣어도 뜨지 않으면
  `relaunch_failed`다. 다른 도우미가 `/exit` 중인 기록을 만나면 `not_ready:exiting`으로 끝난다. sweep은
  그 프로세스가 아직 세션을 등록하고 있으면 120초까지 기록을 두고 기다린다. 다른 프로세스가 세션을
  등록했거나 그 프로세스가 120초 넘게 남았거나 기록한 지 8시간이 지나면 기록을 지운다. 셸에서 뜬 세션이
  아니거나 새 프로세스로 옮길 수 없는 옵션이 있으면 상태에 `restart_refused:not_relaunchable`과 대화 ID를
  남긴다. 사용자는 초안을 마무리한 뒤 원래 작업 폴더에서 `claude --resume <대화 ID>`로 이어 간다.
- 작업 정지: 에뮬레이터나 dev 서버 같은 백그라운드 작업은 끝나지 않는다. 그런 작업이 도는 세션은
  한도에 멈춘 뒤 옛 계정 한도가 풀릴 때까지 멈춰 있었다(2026-11-30 에뮬레이터 세션: 12:21 전환 뒤
  도우미가 작업이 끝나기만 기다렸고, 세션은 14:17부터 한도에 멈춤). 그래서 한도 오류가 기록된 지
  10분(`TASK_GRACE_SECONDS`)이 지나도 작업이 돌면 그 작업을 멈춘다(2026-11-30 사용자 결정).
  Claude Code 2.1.332는 백그라운드 작업이 돌면 `/restart`를 거부하므로(실행 파일의 「Can't restart
  while work is running in the background」) `/restart`는 넣지 않는다. `/exit`를 넣으면 「Background
  work is running」 선택창이 뜬다. 도우미는 그 프로세스에 SIGTERM을 보내 끝내고 위처럼
  다시 띄운 뒤 이어하기 지시를 넣는다. 그 지시를 받은 Claude가 멈춘 작업을 확인해 필요하면 다시 띄운다.
  「Exit and stop tasks」는 고르지 않는다. 그 선택은 예약 작업(`/loop`, cron)을 아예 끝내 `--resume` 뒤에도
  돌아오지 않는다. SIGTERM은 선택창이 떠 있어도 세션과 백그라운드 셸을 끝내고, 예약 작업은 `--resume` 뒤에
  돌아온다. `/restart`도 예약 작업을 지킨다(2026-12-28 2.1.358 시험 세션).
  선택창은 초점과 관계없이 첫 선택지 「1. Exit and stop tasks」와 마지막 줄 「Enter to confirm」으로 알아본다.
  선택창 문구는 대소문자와 관계없이 비교한다. 2.1.351은 마지막 줄을 「enter to confirm」으로 그려, 대소문자를 가리던
  판정이 선택창을 놓치고 세션을 옛 계정으로 그 앞에 두었다(2026-12-18 03:52).
  한도에 멈추지 않은 세션은 전처럼 작업이 끝나기를 기다린다. 이런 세션에서 `/exit`가 선택창을 띄우면 목록이
  모두 예약 작업(「scheduled task」 줄)일 때만 같은 방법으로 다시 띄운다. 다른 작업이 있거나, 목록을 줄인
  「… +N items」 줄이 있거나(행 수 − 13개까지만 보여 준다), 목록 위쪽이 화면 밖이면 Esc로 닫고
  `not_ready:background_work`를 남긴다.
- 백그라운드 세션(`/background`나 `claude --bg`로 띄운 세션, 등록 `kind: bg`)은 다루지 않는다.
  `/restart`가 없고, 유일한 재시작인 `claude respawn <id>`는 그 세션을 보던 창을 셸이나 세션 목록으로
  떨어뜨린다. 한도에 멈추면 `claude respawn <id>`로 다시 띄운 뒤 세션을 열어 이어서 입력한다.
- 입력: 도우미는 창마다 하나인 입력 잠금 안에서 마지막으로 빈 입력창을 확인한 뒤 넣는다. 이어하기 지시 같은 글은
  cmux `terminal.paste` 한 요청으로 문자와 Enter를 보낸다(cmux 0.64.22). `/restart`와 `/exit`는 `terminal.input`으로
  Enter 없이 넣고, 입력창이 정확히 그 명령으로 그려졌을 때만 Enter를 누른다. 입력창이 안 보이거나 명령이 아직 다
  그려지지 않았으면 3초까지 다시 본다. 마지막 확인 뒤 사용자가 친 글자만 먼저 그려진 화면도 마찬가지다. 그래도 그
  명령이 아니거나 Enter가 30초 넘게 거절되면 Enter 없이 명령을 지운다.
  지우기 직전에 한 번 더 읽어 그사이 사용자가 친 글자가 보이면 지우지 않는다. cmux가 아직 시작하지 않은 터미널의
  입력을 쌓아 두면(`queued`) 같은 수의 지우기를 뒤에 쌓아 거둔다. 마지막 확인과 Enter 사이에 친 영문자, 숫자, `_`,
  `-`, `:`는 `/restartx` 같은 모르는 명령이 되어 모델에 가지 않고, 공백 뒤 글자는 명령 인자가 된다(Claude Code
  2.1.333~2.1.337). 확인과 전송 사이(약 0.01~0.02초)에 친 글자가 섞여 모델에 갈 프롬프트가 되면
  `UserPromptSubmit` 훅(`prompt_hook.sh`, 「최초 설정」 5단계)이 막는다. 도우미는 넣기 직전에 상태 폴더 `typing/`에
  세션 ID와 넣을 글을 적고(60초 뒤 만료) 넣은 뒤 1초 동안 훅의 판정을 기다린다. 훅은 그 세션의 표시와 같은
  프롬프트(앞뒤 공백 무시)는 통과시키고 표시를 지운다. 표시를 담았지만 같지 않으면 한 번 막는다. 막힌 자동 입력은
  다음 도우미, 1분 점검이나 관리 실행기의 다음 확인이 다시 넣고, 사용자가 친 글은 Claude Code가 막은 이유와 함께
  보이는 「Original prompt」에 남는다. Claude Code 2.1.335~2.1.337은 명령으로 실행되는 `/restart`와 `/exit`에는 이
  훅을 돌리지 않는다. 훅이 없거나 1초 넘게 늦게 돌면 섞인 글이 모델에 갈 수 있어서 이어하기 지시 끝에
  「직전 프롬프트가 부족하거나 이상하면 질문하고 이어서 해」를 붙인다. 다시 뜬 세션을 한도 선택창이
  가리면 위의 한도 선택창 규칙대로 고른 뒤 이어하기 지시를 넣는다. cmux CLI는 도우미 환경의
  `CMUX_BUNDLED_CLI_PATH`를 먼저 쓴다. cmux 0.64.22가 자기 터미널에 넣는 앱 안 CLI 경로라
  `/Applications` 밖에 둔 앱도 찾는다. 느리거나 거부된 ps나 cmux 호출 하나는 30초 동안 다시 시도한다.
  2026-11-30 12:21 전환에서 화면 읽기 한 번에 포기한 도우미의 세션은 옛 계정에 2.6시간 남았다.

도우미는 전환 시각부터 최대 8시간 동안 같은 프로세스의 재시작을 확인한다.
기다리는 동안 3초마다 전환 기록과 그 세션의 등록 파일이 바뀌었는지 보고 바뀌면 곧바로 다시 확인한다.
그 밖의 확인은 3초부터 30초까지 늘린 간격으로 한다. 등록 파일이 그대로인 동안 프로세스 확인(ps)은
10분에 한 번만 한다. 90초가 넘는 기다림은 감시에 맡긴다(아래).
창별 진행 상태를 디스크에 기록해 도우미가 다시 떠도 확인을 계속한다. 기록은 가장 최근 전환을 기다릴
때만 이어받는다. 기다리던 도우미가 죽으면 기록이 남는데, 다음 전환의 도우미가 그 기록의 끝난 프로세스를
보고 모두 `session_ended`로 끝났다(2026-11-30 15:00). 같은 전환의 기록이라도 그 프로세스가 끝났으면
지금 그 대화를 연 프로세스로 다시 판단한다. 2026-11-27 11:39에 사용자가 다시 띄운 세션은 이 처리가
없어 턴 끝 6번이 모두 `session_ended`로 끝났다.
8시간이 지나면 세션이 전환 전에 받은 토큰이 만료돼, Claude Code(2.1.331)는 다음 요청 때 저장된
로그인을 다시 읽어 바뀐 계정을 쓴다. 그래서 그때까지 한도에 멈춰 있는 세션(기간이 끝나기 10분 안에
멈췄거나 입력창 초안 때문에 기간 안에 다시 띄우지 못했거나 기간이 지난 뒤 훅이 처음 본 경우)은 재시작
없이 이어하기 지시만 넣는다. 작업이 끝나거나 멈춘 지 10분이 지나면 넣고, 넣은 글은 작업을 멈추지 않는다.
같은 멈춤에 한 번만 넣어 바뀐 계정도 한도면 반복하지 않는다. 8시간은 실제 시계라 잠자는 동안에도
흐른다(2026-11-25: 02:46 다크 웨이크에 기간이 지나 이어하기 없이 끝났던 일을 고침).
전환 뒤 새로 뜬 프로세스가 그 전의 한도 멈춤에 서 있으면 이미 새 계정을 쓰므로 새 전환을 기다리지 않고
이어하기 지시를 넣는다(`continued_after_restart`). 이어하기를 미룬 재시작이나 사용자 또는 cmux가 다시
띄운 세션이 그렇다. Claude Code 2.1.333은 이렇게 다시 뜨면 초기화 때 하려던 자체 자동 이어하기도 취소한다.
재시작 없이 이어하기를 넣으려고 기다리는 동안 새 전환이 오면 기다림을 끝내고 그 전환으로 다시 띄운 뒤
이어하기 지시를 넣는다. 그 세션은 앞 전환의 로그인을 쥐고 있을 수 있다.

도우미는 턴이 끝날 때 훅이 띄우므로, 도우미가 끝난 뒤에도 멈춰 있는 세션은 다음 턴이 없어 다시
깨울 계기가 없다. 그래서 상주 감시 프로세스 하나(`refresh_hook.py --watch-switches`, `--sweep`도 같다)가
모든 세션이 쉬는 동안에도 1분마다 멈춘 세션을 찾는다. 한도나 끊김으로 멈춘 세션(이어하기 횟수가 남은
것)과 다시 띄우다 만 세션(`relaunch-<키>.json`) 가운데 맡은 도우미나 감시에 맡긴 기다림(아래)이 없는 세션에
도우미를 띄운다. 그런 세션은 이어하기 횟수를 세려고 대화 기록을 훑기 전에 거른다. 감시는
상태 폴더를 kqueue로 지켜봐 새 전환도 바로 분배한다. 전환 분배와 1분 점검은 서로의 실패에 막히지 않는다.
어느 단계든 실패한 차례 뒤에는 그사이 상태 폴더가 바뀌어도 3초(`WAIT_STEP_SECONDS`)를 쉬고 나서 다시 본다.
같은 1분 점검은 `/exit`의 「Background work is running」 창이 2분(`UNATTENDED_QUESTION_SECONDS`) 넘게 답 없이
떠 있으면 Esc로 닫는다. 창이 떠 있는 동안에는 예약 작업과 받은 메시지가 멈추고, 닫으면 그대로 이어진다
(2.1.358, 2026-12-28 실측). 도우미가 다루는 세션의 창은 그 도우미에게 둔다.
세션의 cmux 창은 그 프로세스 환경의 `CMUX_SURFACE_ID`로 찾는다. cmux는 cmux 안에서 시작한
프로세스만 받으므로(「only processes started inside cmux can connect」) 상시 서비스가 아니라 세션
훅이 감시를 띄운다. 턴 끝 훅은 감시가 없거나 뜬 지 1시간이 넘었거나 `refresh_hook.py`나 `refresh.py`가
바뀌었을 때만 새 감시를 띄운다(1분에 한 번까지). 새 감시가 자리를 넘겨받으면 옛 감시는 끝난다.
2026-11-27 15:34에 뜬 감시는 12-01에도 세 커밋 전의 코드와 그사이 닫힌 창의 cmux 권한으로 돌고 있었다.
tmux나 screen 안의 세션과 다른 프로필로 띄운 세션은 다루지 않는다. 도우미가 기다리다 포기한 멈춤은
대화 기록이 바뀌거나 새 전환이 올 때까지 다시 띄우지 않는다(`stop-<키>.json`). 멈춘 세션의 이어하기
횟수는 대화 기록의 크기와 수정 시각이 같은 동안 `stop_counts.json`에 둔 값을 다시 쓴다. 등록이 사라진
세션의 `continue-`, `stop-`, `tasks-`, `plugin-reload-` 기록은 7일 동안 바뀌지 않으면 지운다.
감시는 자기가 띄운 도우미가 끝나면 거둬 `<defunct>`로 남기지 않는다. 다른 프로세스(대시보드의 정리 작업 등)가
상태 폴더의 `reap-helpers.sock`(0600)에 연결하면 감시는 1분 점검을 기다리지 않고 바로 깨어 끝난 도우미를
거두고 거둔 pid 목록을 JSON 한 줄로 답한다. 감시 자리를 쥔 감시만 이 소켓을 만들고 끝날 때 지운다.

도우미가 한 자리에서 90초(`PARK_SECONDS`)를 넘겨 기다리게 되면 그 기다림을 상태 폴더의 `parked-<도우미 잠금>.json`에
맡기고 결과를 남기지 않고 끝난다. 맡기는 기다림은 새 전환, 재시작할 조용한 빈 입력창, 기간이 끝날 때까지의 대기,
미룬 이어하기, 재시작 없는 이어하기, 끊긴 턴의 이어하기다. 감시가 자리 기록(`switch_watch.json`)에
`wakes_parked: true`를 적고 감시 잠금을 쥐고 있을 때만 맡긴다. 맡긴 기다림을 모르는 옛 코드의 감시가 아직 돌거나
감시가 없으면 도우미는 전처럼 스스로 기다리며 확인할 때마다 다시 묻는다. 감시는 맡긴 기다림마다 도우미와 같은
확인을 30초마다, 기한에, 그리고 전환 기록(`session_refresh.json`)이나 그 세션의 등록 파일이 바뀌면 3초 안에 한다.
한 차례의 확인들은 프로세스 목록 하나를 나눠 쓴다. 기다리던 것이 오거나 세션이 끝나거나 기한이 지나면 그 자리에서
같은 기한으로 이어 갈 도우미를 띄운다. 여럿이면 2초 간격으로, 새 전환 분배보다 먼저 띄운다. 맡긴 기다림이 있는
세션에는 턴 끝 훅, 전환 분배와 1분 점검이 같은 종류의 도우미를 새로 띄우지 않는다. 다만 끊긴 턴의 이어하기를 맡긴
세션에서 턴이 새로 끊기면 훅이 띄운 새 이어하기 도우미가 그 기록을 지우고 처음부터 본다. 이 확인들은 상태 폴더에
파일을 만들거나 지우지 않아, 기다림이 있어도 상태 폴더를 지켜보는 감시와 서비스를 깨우지 않는다. 기다림 하나의
확인이 실패하면 그 기다림만 다음 확인으로 넘기고 다른 기다림, 전환 분배와 1분 점검은 그대로 한다. 이런 실패로는
감시가 끝나지 않는다. Mac이 켜지기 전에 맡긴 기록은 지운다.

재시작 뒤 120초 안에 세션이 조용해지지 않거나 입력창이 비지 않아 끊긴 턴(도구 호출 중 끊긴 턴, 답을 받지
못한 요청)의 이어하기를 미루면(`restarted_continuation_deferred`) 도우미는 그 턴을 창별 진행 기록에 남긴다.
그 전환의 8시간 기간 안에는 1분 점검이 이 기록이 있는 창의 세션에 전환 분배 때와 같은 도우미(세션이 터미널
앞에 있을 때만 입력)를 다시 띄운다. 도우미는 세션이
쉬고 입력창이 비면 이어하기 지시를 한 번 넣는다(`continued_after_restart`). 이미 넣었거나
(`continuation_already_tried`) 사용자가 다른 메시지를 보냈거나 대화 끝이 더는 그 턴이 아니면
(`continuation_superseded`) 넣지 않고 기록을 정리한다. 기간이 끝날 때까지 못 넣으면 `continuation_deferred`다.
기다리는 동안 새 전환이 오면 그 전환으로 다시 띄운 뒤 지시를 넣는다. 재시작을 맡은 도우미가 결과를 남기지
못하고 끝나(오류나 강제 종료) 진행 기록이 대기(`waiting`)에 머문 세션도 1분 점검이 같은 도우미로 다시 맡긴다.

`session-restarts.log`에서 재시작 도우미와 훅의 결과를 확인할 수 있다. 끊긴 턴의 이어하기 결과는 앞의
「잠자기, 연결 끊김」 문단에 있다.

| 결과 | 뜻 |
|---|---|
| `restarted`, `restarted_and_continued`, `restarted_continuation_deferred` | 다시 띄움. 이어하기 지시를 넣었거나 넣을 빈 입력창을 찾지 못함 |
| `restarted_dialog_open` | 다시 띄웠지만 도우미가 모르는 창이 열려 있음. 사용자에게 둠 |
| `continued_after_window`, `continued_after_restart` | 재시작 없이 이어하기 지시를 넣음 |
| `waiting:<이유>` | 감시 중 대기 사유가 바뀜. `input_draft`는 초안, `input_hidden`은 입력창이 안 보임, `input_status`는 상태줄을 인식하지 못함, `limit_notice`는 한도 오류 줄에서 화면이 끝남. 그 밖에는 `busy`, `background_work`, `dialog`, `unregistered` 또는 조회 실패의 예외 이름. 화면과 입력 내용은 기록하지 않음 |
| `continuation_deferred` | 이어하기 지시를 넣을 빈 입력창을 찾지 못함 |
| `continuation_already_tried` | 같은 멈춤에 이미 이어하기 지시를 넣음 |
| `continuation_superseded` | 미룬 이어하기의 턴 뒤로 사용자 메시지나 답이 와서 넣지 않음 |
| `not_ready`, `not_ready:background_work`, `not_ready:exiting` | 조용한 빈 입력창을 찾지 못해 넣지 못함, 백그라운드 작업 대기, 다른 도우미가 보낸 `/exit`가 끝나기 전 |
| `not_ready:input_<사정>`, `continuation_deferred:input_<사정>` | 넣는 사이 입력창이 바뀌었거나 훅이 막아 넣지 못함. `mixed`(입력창이 명령으로 끝나지 않거나 지우기 직전 입력창이 바뀌어 그대로 둠), `changed`(명령 앞 사용자 글자는 두고 명령만 지움), `slow`(3초 안에 다 그려지지 않아 지움), `hidden`(입력창이 안 보여 그대로 둠), `touched`(지우다 사용자 글자를 지웠을 수 있음), `queued`(cmux가 쌓아 둔 입력을 거둠), `blocked`(프롬프트 훅이 막음, 다시 넣음) |
| `no_switch` | 기다린 전환이 오지 않음 |
| `exit_question_closed` | 2분 넘게 답이 없는 `/exit` 확인 창을 닫음. 세션은 이어짐 |
| `restart_refused:<이유>` | `not_relaunchable`, `remote_control`, `other`, `session_owner`(계정을 묻는 창에 「Continue, and don't ask again」이 없거나 확인 창에 「Continue」가 없음), `limit_options`(한도 선택창에 「Stop and wait for limit to reset」이 없음), `resume_choice`(이어하기 선택창에 「Resume full session as-is」가 없음), 그 셋 뒤의 `:focus_unmoved`(화살표 뒤 30초 동안 초점이 옮겨지지 않은 창)와 `:enter_undrawn`(Enter 뒤 30초 동안 그대로인 창). 사용자에게 둠 |
| `relaunch_failed`, `relaunch_failed:not_exited`, `relaunch_failed:not_registered`, `relaunch_failed:still_running` | 다시 띄우기 실패. `not_exited`와 `not_registered`는 다음 sweep이, `still_running`은 다음 도우미가 재시작부터 이어받음 |
| `session_ended:<이유>` | `gone`(프로세스 끝남), `unregistered`(등록 없음), `user_continued`(사용자가 한도 멈춤 뒤 이어 감) |
| `hook_error:<예외>` | 훅의 한 단계가 예외로 실패함 |
| `hook_unavailable:<이유>` | 훅이 대화 기록이나 등록을 읽지 못해 도우미를 띄우지 않음. 멈춘 채 남으면 감시가 이어받음 |
| `config_error:terminal` | 설정의 `terminal`이 틀려 아무것도 띄우지 않음 |
| `watch_error:<예외>` | 감시의 한 단계나 맡긴 기다림 하나의 확인이 실패함. 세션 칸은 `watch`이고 같은 예외가 이어지는 동안 예외 이름마다 한 번만 남김 |
| `error:<예외>` | 도우미가 예외로 끝남 |

`not_ready`, `resume_not_ready`, `continuation_deferred` 뒤에는 마지막 확인이 실패했으면 그 예외 이름이
붙는다(`not_ready:TimeoutExpired`).

각 대화 맥락은 그대로 남는다. 별도 `CLAUDE_CONFIG_DIR`, 환경변수나 파일 디스크립터로 넘긴 토큰,
API 키, 다른 API 주소, 게이트웨이와 외부 모델 제공자(Bedrock, Vertex, Foundry, AWS, Google Cloud,
Mantle), federation 설정이 있는 실행은 지원하지 않는다. 목록은 `refresh.py`의 `ALTERNATE_PROFILE_ENV`이고
Claude Code 2.1.333 기준이다.
두 계정 모두 막히면 전환기만 기다리며, 실행 중인 Claude의 요청을 강제로 중단하거나
이미 실패한 요청을 자동으로 재시도하지 않는다. 기본 서비스 로그는 상태 디렉터리에
저장한다. 서비스 제거는 현재 Claude 계정이나 저장된 인증을 삭제하지 않는다.

### 백그라운드 세션

감시 프로세스는 1분 점검마다 `claude agents --json --all`로 백그라운드 세션(`claude --bg`, `/bg`)을 찾아
`background_sessions.py`로 이어 간다. 백그라운드 세션은 자기 창이 없고 띄운 창의 `CMUX_SURFACE_ID`를 물려받는다(2.1.358,
2026-12-28 시험). 그 창에 키를 넣으면 다른 세션에 들어가므로 Claude Code의 명령만 쓰고, 이 세션의 턴 끝 훅은 한도에
멈췄을 때 사용량 조회만 요청한다.

- 한도 멈춤: 멈춘 뒤 계정이 바뀌었거나 전환 전에 뜬 프로세스가 멈췄으면 `claude stop`한 뒤
  `claude --bg --resume <전체 세션 ID>`로 이어하기 지시(`CONTINUE_PROMPT`)를 보낸다. 감독 프로세스가 이미 끝낸 세션도
  이어 간다.
- 끊긴 턴: 대화형 세션과 같은 조건과 횟수로 이어하기 문구(`RESUME_PROMPT`)를 보낸다.
- 쉬는 세션: 전환 전에 떴으면 `claude respawn`으로 다시 띄운다. 문구는 보내지 않는다.
- 기다림: 멈춘 세션에서 작업이 돌거나 터미널이 붙어 있으면 멈춘 지 10분까지 기다린다. 쉬는 세션은 작업이 돌거나
  터미널이 붙어 있는 동안 다시 띄우지 않는다. 입력창의 초안을 볼 수 없어서다.
- 그대로 두는 세션: 답을 기다리는 창이 떠 있는 세션(한도 멈춤과 끊김은 제외), `claude stop`으로 멈춘 세션, 같은 대화를
  터미널에서 다시 연 세션, 멈춘 지 7일이 넘은 세션, 이름이 `night-`로 시작하는 밤 작업 세션(스스로 깨운다).
- 같은 멈춤이나 같은 전환에는 세 번까지만 시도한다.
- 보던 탭: 끄기 직전에 `claude attach <세션 ID>`가 화면을 잡고 있던 cmux 탭을 시도 기록에 두었다가, 세션이 이어진 뒤
  그 탭의 zsh가 프롬프트로 돌아와 있으면 `attach`를 다시 넣는다. 15초 안에 돌아오지 않거나(다른 명령이 도는 탭) 닫힌
  탭은 그대로 둔다. 세션 이름으로 붙은 탭과 `claude agents` 화면에서 연 세션은 찾지 않는다.

`claude stop`은 프로세스가 끝나기 약 2초 전에 돌아온다. 그 사이에 이어 가면 같은 대화의 사본이 따로 뜬다(2026-12-28
시험). 도우미는 프로세스가 끝난 것을 확인하고 이어 가며, 그래도 사본이 뜨면 그 사본을 멈추고 `background_failed:copied`를
남긴다. cmux가 감싼 `claude`는 옵션을 덧붙여 늘 사본을 만들므로 `config.json`의 `claude_executable`을 부른다.
결과는 `session-restarts.log`에 `background_continued`, `background_resumed`, `background_restarted`,
`background_failed:<이유>`, `background_error:<종류>`로 남는다. 보던 탭이 있었으면 그 뒤에 `background_reattached`나
`background_tab_left`(그대로 둔 탭이 있음)가 한 줄 더 남는다.

감시는 cmux의 대화형 세션이 띄운다. 대화형 세션을 한 번도 열지 않으면 백그라운드 세션도 이어 가지 않는다.

### plugin 업데이트 후 PreToolUse 파일이 사라졌을 때

Claude Code는 실행 중인 프로세스가 사용하는 plugin 버전을 캐시에 보관한다. 계정 자동변환기의
`Stop` 훅은 현재 턴에 실제로 기록된 `PreToolUse` 오류, 사라진 경로와 해당 marketplace plugin의
새 설치 경로를 대조한다. 세 가지가 일치하면 그 대화에 한 번 알린다.

cmux 도우미는 같은 Claude 프로세스가 포그라운드에서 작업을 마치고 입력창이 빌 때까지 기다린다.
그때 Claude의 `Chat` 키 바인딩으로 기본 명령 `/reload-plugins`를 직접 실행한다. 단축키도 다른 도우미 입력과
같은 창 입력 잠금 안에서 마지막 확인을 거쳐 누르고, 프롬프트 훅 표시(「입력」)는 남기지 않는다. 초안과 승인 대기는
사용자가 계속 처리한다. `install.sh`는 `Ctrl+Q`가 비어 있을 때 이 바인딩을 등록한다.

`switcher.py status`의 `last_plugin_hook`에 마지막 대화 ID, plugin, 이전·새 버전과 상태가 남는다.
`reloaded`는 해당 명령의 성공 응답과 새 버전에 남은 같은 PID의 사용 표시를 함께 확인한 상태다.
Claude가 적용을 보류했거나 제출 결과가 불분명하면 `unconfirmed`, 이미 사용 중인 키 때문에
전송할 수 없으면 `binding_unavailable`로 표시한다. [Claude Code의 plugin 캐시](https://code.claude.com/docs/en/plugins/loading#cleanup-of-previous-versions)

## 검증

```sh
cd "$HOME/git/mac-setup/claude/account-switcher"
python3 -m unittest discover -s tests -v
```

공용 코드 테스트 명령은 [공용 코드 문서](switchcore/README.md)의 「테스트」에 있다.

정책, 토큰 보존, MCP 보존, 설정 쓰기 실패 복구, 프로세스 종료 복구,
초기화 시각 예약, 조회 제한 대기, 리다이렉트 거부를 실제 계정 없이 검증한다.
2026-11-16 당시 테스트 116개 중 115개를 통과했고, 확인창을 띄울 수 있는 과거
임시 Keychain 상호 운용 테스트 1개는 생략했다. 패치 버전 변경 수용, 실제
인증 구조 변경 차단, 같은 실행 파일이면 검사 생략, 짧은 인증의 `security -i` 전달·대형 연동 인증의 인자 전달,
키체인 오류 시 halt·resume, 읽기 검증, 전환 중단 복구,
중복 사용률 조회 제거와 토큰 변경 시 재검증, 교체 시각 기록과 턴 끝 재시작
(작업 중·백그라운드 셸·서브에이전트·입력 중 글이 있으면 넣지 않음, 이름 붙은 세션의
입력창 테두리, 한도 오류 뒤 이어서 입력과 작업 알림 무시, 교체보다 먼저 온 한도의
교체 대기·`no_switch`, 한도 멈춤 세션의 백그라운드 작업 10분 대기와 그 뒤 작업 정지, 2026-12-10부터는 한도 선택창의 「Stop and wait」 선택,
이름과 상관없이(셸로 감싼 설정 포함) stdio MCP 서버 자식 제외, `finished` 표시와 프로세스 시작 시각으로 본 하위
에이전트, 정리 답 뒤 한도 안내, 입력창 아래 한도 안내, 대기 기록을 이어받은 한도 멈춤 세션의 작업
정지, 모드 뒤 상태 항목, `<defunct>` 자식, `/restart` 거부 뒤 `/exit`와 `--resume`, 다른 프로세스
argv 읽기, 기간 뒤 작업이 돌아도 넣는 이어하기, 앞 전환의 대기 기록 무시, 로그인 만료 뒤 새 로그인을 기다리는
이어하기)을 포함한다. 2026-12-01 점검 뒤 감시 프로세스의 1분 sweep과 인계, 전환 분배 간격, 다시 띄우기
재시도와 다음 sweep의 이어받기, 예약 작업을 보이는 `/exit` 선택창, Stop 훅이 알린 백그라운드 작업, 서비스
대기의 잠자기와 다크 웨이크, 연속 429 간격, 깨진 상태 파일, 빈 로그인 교체, 주간 전용 계정, 모르는 한도,
보관본 이전, `doctor`의 Python 검사 시험을 더했다. 그 뒤 검토에서 보관본 이전의 되돌리기와 옛 항목 지우기,
만료된 지금 로그인, 로그인마다 나눈 전환 기록, 깨진 `halt.json`과 `roster.json`, 다시 쓰는 HTTPS 연결,
`/exit` 중인 다시 띄우기 기록과 끝나지 않은 옛 프로세스, 목록을 줄인 `/exit` 선택창, 로컬 명령 뒤의 마지막
턴, 미룬 이어하기의 재시도, 이어하기 도우미의 `pmset` 모름, 감시의 도우미 회수 시험을 더했다. 그 뒤 12-07까지
죽은 주인이 남긴 Claude 잠금 넘겨받기와 깬 직후 살아 있는 주인의 잠금 지키기, 감시에 맡긴 기다림, 실제 폴더
대기로 본 감시의 바쁜 루프, 기다림마다 나눈 감시 오류, SecurityAgent 없이 실패한 호환성 검사의 blocked와 다음
주기 재검사, 실패 단계 기록, 슬래시 명령의 그리기 확인과 거두기(명령 바로 앞에 사용자가 친 글자 포함), 프롬프트 제출 훅과
막힌 자동 입력의 재입력, 계속 실패하는 전환 분배 뒤 감시의 쉼과 1분 점검, 세션이 살아 있는 오래된 인계 영수증 정리,
기본 모델이 아닌 모델의 전용 한도, 연결 단계(시간 초과, TLS 핸드셰이크)에서 실패한 토큰 갱신의 예약 해제, 새 메시지
없이 직접 `/exit`한 대화가 전환 때 본 작업으로 받는 복구 지시 시험을 더했다. 2026-12-07 기준 614개 중 613개를 Python 3.10.21, 3.14.7, 3.15.2에서 통과했고 Keychain 상호 운용
테스트 1개는 생략했다.
2026-11-27 시험 세션(cmux 작업 공간, 시험 상태 폴더)에서 `/exit` 뒤 `--resume`이 6.2초 만에 새
pid로 떴고 `--settings` JSON과 `--model`, `--effort`, `--permission-mode`가 같았다.
2026-11-30 14:39~14:43 한도에 멈춘 실제 세션(에뮬레이터 백그라운드 셸)에 도우미와 같은 cmux 명령을
손으로 넣었다. `/exit` 뒤 「Background work is running」 선택창이 떴고, Enter 뒤 3초 만에 셸이 창을
되찾았다. `--resume` 명령 뒤 3초 만에 새 pid로 떠 이어하기 지시에 한도 오류 없이 응답했다.
2026-11-30 15:15 시험 세션(cmux 작업 공간, 시험 상태 폴더, `CMUX_SURFACE_ID`를 지운 셸)에 백그라운드
`sleep`과 11분 전 한도 오류를 두고 도우미를 돌렸다. 도우미는 13초 만에 `/exit` 선택창에서 작업을 멈추고
새 pid로 다시 띄운 뒤 이어하기 지시를 넣었고(`restarted_and_continued`), 다시 뜬 세션은 멈춘 작업을
처음부터 다시 실행했다.

2026-11-13 16:04 시험 세션에서 턴이 끝난 뒤 훅이 `/restart`를 넣었고, 다시 뜬 세션이
앞선 대화를 기억했으며 다음 턴에는 재시작하지 않았다. 실행 중 세션도 바뀐
`settings.json` 훅을 다음 턴부터 읽는다(전사 기록 `stop_hook_summary`로 확인).

실제 계정으로 회사 계정에서 개인 계정으로 복귀한 뒤 공식 CLI의
`auth status --json`이 개인 계정에서 `loggedIn: true`를 반환했고, 기존 MCP
연동 인증 5개가 보존된 것을 확인했다. 실제 90% 도달 시점과 초기화 시각에
대한 동작은 이후 운용 기록으로 확인한다.

## 주기별 토큰·한도 사용률 측정

`monitor-start`로 관측을 예약한 동안(아래 「2주 관측 예약」) 백그라운드 서비스가 조회 주기마다
두 계정의 한도 사용률과 로컬 대화 기록에서 새로 관측된 토큰 카운터 증가량을 함께 저장한다. 계획이
없으면 측정하지 않는다. 추가 모델 요청은 보내지 않는다. 정상 전환기 조회 결과를 재사용하고, 버전·인증 검사로
계정 교체가 중단된 경우에는 별도로 사용률만 조회한다. 서버의 조회 제한과
`Retry-After`를 지킨다. 관측 간격은 조회 간격(1~9분)을 따른다.

```sh
python3 "$tool" measure-status
```

`private/claude/account-switcher/measurements/YYYY-MM-DD.jsonl`에 일자별로
기록하고 가장 최근 기록 날짜부터 30일을 보관한다. 시계가 크게 앞으로 가도 한 번에 지우지 않는다.
관측 계획 중에는 계획 시작 뒤의 기록을 지우지 않는다. 일자 기준은 UTC다. 최신 관측은 따로 저장하지
않고 가장 최근 일자 파일의 마지막 완성 줄을 읽는다. 조회 실패는 같은 상태 디렉터리의
`measurement_error.json`에 저장한다.
대화 내용·도구 결과·토큰 문자열·요청 식별자는 기록하지 않는다. 기록 파일은
`0600`, 디렉터리는 `0700`이다.

로컬 Claude Code 대화 기록의 `message.usage`를 입력·캐시 생성·캐시 읽기·출력으로
나눠 집계한다. `message.id`별 카운터 최댓값의 증가분만 더해 스트리밍 콘텐츠
블록과 복제된 세션을 중복 계산하지 않는다. 시작 직후의 기록은 기준점으로만
사용하고, 이후 구간부터 증가량을 센다. 요청 식별자는 메모리에만 보관한다.
데몬을 끈 상태에서 `measure-once`를 다시 실행하면 같은 계획의 직전 표본이
555초(가장 긴 조회 간격 540초에 15초를 더한 값) 이내일 때 로컬 기록에서 기준점을 재구성하여 그 사이의 증가량을 센다.
한 줄은 1 MiB까지만 해석한다. 초과한 줄은 작은 조각으로 건너뛰고 읽기 오류로 표시한다.
미완성인 큰 줄도 다음 조회에 처음부터 읽지 않으며, 다음 정상 줄부터 집계를 재개한다.

사용률 차이는 같은 계정·같은 한도·같은 초기화 구간에서만 계산한다. 초기화,
감소한 카운터, 오래된 조회값, 계정 교체, 긴 관측 공백은 사용률 차이나 토큰의
계정 추정에서 제외한다. 요약의 최대치는 실제 관측 간격(30~555초)에서의 증가폭이며
정확한 연속 60초 최대치가 아니다. 100%에 닿은 관측은 포화 상태로 표시한다.
로컬 토큰과 서버 차감에는 스트리밍·집계 반영 지연이 있고, 다른 기기와 Claude
웹 사용량은 로컬 토큰에 없으므로 둘의 대응은 추정치다. 0%포인트 변화도 실제
토큰 소모가 없었다는 의미가 아니다.

측정용 Keychain 읽기는 `kSecUseAuthenticationUIFail`로 암호창을 금지한다.
현재 항목을 읽지 못하면 암호화된 기존 계정 보관본을 사용한다. halt 중에는 보관본을 읽지 않는다
(「인증과 복구」). 활성 계정의
보관된 토큰이 만료되면 해당 계정은 조회 불가로 표시하며, 활성 계정의 오래된
refresh token으로 갱신하지 않는다. 비활성 계정의 만료 토큰만 갱신해 보관한다.
측정은 Claude Code의 현재 인증 항목과 계정 메타데이터를 쓰지 않는다.

2026-11-13에 패치 버전 고정 검사로 중지되던 문제와 Keychain 읽기·쓰기
호환성을 수정하고 실제 자동 전환을 복구했다. 측정 결과로 90% 기준을 자동
변경하지 않는다. 암호창을 띄운 과거 임시 항목 테스트는 자동으로 실행하지 않는다.

공식 자료: [인증 저장 방식](https://code.claude.com/docs/en/authentication#credential-management),
[사용량과 초기화 시각](https://code.claude.com/docs/en/statusline#available-data).

## 2주 관측 예약

2026-11-13에 사용자가 요청한 전환 기준은 90%다. 다음 명령으로 현재 설정과
측정 계획을 조회한다.

```sh
python3 "$tool" status
python3 "$tool" monitor-status
```

`monitor-start --days 14`는 시작 시각부터 14일간 관측을 예약한다. 이미 진행 중인
계획이 있으면 같은 계획을 반환하며 종료 시각을 연장하지 않는다. 시작할 때와
이후 매 24시간마다 로컬 보고서를 만들고, 종료 시각에는 전체 기간의 최종
보고서를 만든다. 컴퓨터가 꺼져 있거나 잠자기 중이면 다음 서비스 실행 시
밀린 날짜의 보고서를 각각 해당 마감 시각까지의 데이터로 생성한다. 메타데이터 조회 제한 때문에 실제 조회 간격이 길어진 경우도 보고한다.

보고서는 `private/claude/account-switcher/monitoring/<시작시각>/`에 저장한다.
`latest.md`는 최신 누적 요약, 날짜별 Markdown·JSON은 각 검토 시점의 보고서,
`final.md`·`final.json`은 최종 보고서다. 보고서 경로는 `monitor-status`의
`last_report`에도 나온다. 관측이 끝나면 측정용 추가 조회와 원시 스냅샷 수집은
멈추고 보고서는 보존한다. 계정 전환 서비스의 기존 동작은 별도로 유지한다.

개인 계정의 5시간 한도에서 실제 Opus 5.5 사용 구간이 있는지 확인하고, 한도별
실제 관측 간격의 사용률 증가폭, 남겨 둔 여유와의 비교, 조회 실패·누락·긴 공백을 정리한다.
다른 모델만 사용했거나 개인 계정 사용이 없으면 근거 부족으로 표시한다.
관측값으로 향후 안전을 보장하거나 전환 기준을 자동 변경하지 않는다.
이 검토는 새 모델 요청·화면 조작·외부 메시지 전송 없이 기존 서비스에서 실행한다.
