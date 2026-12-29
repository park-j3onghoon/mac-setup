# 공유 Playwright 브라우저 연결

Codex와 Claude Code의 기본 연결은 창 없이 실행되는 Chrome 전용 프로필(AI 전용 Chrome)을 사용한다. 여러 세션이 로그인 상태를 공유하며 각 세션은 자신이 연 탭과 팝업을 관리한다.

## 세션 사용 규칙

- 브라우저 작업 전에 `~/git/mac-setup/private/codex/playwright/profiles.md`가 있으면 읽고 해당 계정이나 보드에 지정된 연결과 로그인 절차를 쓴다. 개인 프로필을 지정한 작업만 해당 프로필을 쓴다. 사용자 Chrome에 링크를 열어 준 뒤에도 자동 탐색과 검증은 AI 전용 Chrome에서 계속한다.
- 기본 연결인 `ai-teddy` MCP의 주소는 `http://127.0.0.1:8934/mcp`다. Codex에서는 `codex mcp get ai-teddy`로 현재 `CODEX_HOME`의 주소를 확인한다. 자동 계정 전환용 설정과 일반 설정에 모두 등록한다. 로그인 도우미도 같은 주소를 쓴다.
- 첫 페이지는 `browser_navigate`로 세션의 시작 탭에 연다. 동시에 두 페이지가 필요할 때만 새 탭을 연다. 자기 작업 탭만 조작한다. 로그인 쿠키가 공유되므로 로그아웃과 계정 전환은 다른 세션에도 영향을 준다.
- 작업을 마치거나 오류로 중단하면 마지막 도구로 `browser_close`를 호출한다. 결과는 링크나 파일로 전달한다. 닫힌 뒤 탭 목록을 조회하면 새 연결이 생긴다. 브라우저를 쓰지 않은 작업은 이 단계를 건너뛴다.
- 내려받은 파일은 응답에 나온 경로에서 바로 `~/Downloads` 같은 영구 위치로 옮긴다. 세션 산출물 폴더의 파일은 7일이 지나면 지워지고, 폴더 전체가 64 MiB를 넘으면 1분이 지난 파일부터 오래된 순서로 지워진다.
- Google 같은 SSO 버튼만 있는 로그인 화면은 도우미 없이 그 버튼을 누른다. SSO 제공자가 비밀번호를 물으면 입력하지 않고 멈춘 뒤 사용자에게 알린다.
- 인증서 경고 화면은 넘기지 않는다. 넘긴 결정은 공유 프로필에 남아 다른 세션과 로그인 도우미도 경고 없이 그 서버를 믿게 된다. 경고가 나오면 멈추고 사용자에게 알린다.
- 로그인 화면이 나오면 `node ~/git/mac-setup/codex/playwright/login-1password.mjs <사이트의 HTTPS 주소>`를 실행한다. 도우미는 1Password에서 그 호스트의 로그인 항목을 찾아 공유 프로필에 로그인하고 결과를 한 줄로 출력한다. 비밀번호와 일회용 코드는 출력하지 않는다. 110초 안에 끝나므로 기본 시간 제한으로 부른다. Codex에서는 1Password 앱과 통신하도록 권한 확장으로 실행한다. 자기 탭을 연 채로 실행한다. 공유 Chrome이 닫히면 세션 쿠키로 유지되는 로그인이 사라진다. 종료 코드별로 아래처럼 하고, 표에 적힌 경우 말고는 다시 실행하지 않는다.

  | 코드 | 뜻 | 할 일 |
  |---|---|---|
  | 0 | `signed in` 또는 `already signed in`(1Password 호출 없음) | 자기 탭을 다시 열어 확인한다. 아직 로그인 화면이면 다시 실행하지 않고 보고한다(다른 출처 iframe 안의 폼, 주소와 제목과 버튼에 로그인 단어가 없는 폼처럼 도우미가 로그인 화면으로 알아보지 못한 폼) |
  | 1 | 비밀번호나 일회용 코드를 넣기 전에 멈춤: 브라우저를 못 씀(8934 꺼짐, 프로필 잠금, 세션 16개, 사용 중), `logins.json` 형식 오류, 잠금 디렉토리 오류 또는 시간 초과 | 사유를 사용자에게 알린다. 사유가 풀리면 한 번 다시 실행할 수 있다(아이디만 보냈을 수 있고 비밀번호와 코드는 보내지 않았다) |
  | 2 | 그 호스트에 맞는 항목이 여럿(제목과 항목 ID 출력) | 사용자에게 고르게 하고 고른 항목 ID를 `~/git/mac-setup/private/codex/playwright/logins.json`에 적은 뒤 한 번 다시 실행한다 |
  | 3 | 맞는 항목이 없거나 항목 URL에 그 호스트가 없음, 아이디 칸이 있는데 항목에 아이디가 없음, `logins.json`이 가리키는 항목 ID가 1Password에 없음 | 그 호스트의 1Password 항목을 등록하거나, 아이디를 채우거나, `logins.json`의 ID를 고쳐 달라고 사용자에게 알린다. 고쳐지면 한 번 다시 실행한다 |
  | 4 | 제출했지만 로그인을 확인하지 못함(제출 뒤 HTTP 오류 응답이나 열리지 않은 페이지 포함). 비밀번호를 낸 직후 로그인 폼이 다시 나오면(5xx 응답 제외) 사이트가 비밀번호를 거절한 것으로 보고 `~/.local/share/codex-playwright/headless/login-locks/<항목 ID>.rejected`를 남긴다. 그 항목을 쓰는 다음 실행은 1Password 항목이 바뀔 때까지 입력 전에 4로 멈추고, 같은 항목의 실행은 호스트가 달라도 차례를 지킨다 | 다시 실행하지 않고 보고한다(계정 잠금 방지). 결과 줄이 1Password 비밀번호 수정을 요청하면 사용자에게 고쳐 달라고 하고, 사용자가 고쳤다고 하면 한 번 다시 실행한다. 사용자가 비밀번호가 맞다고 하면 결과 줄에 적힌 파일을 지운 뒤 한 번 다시 실행한다 |
  | 5 | 1Password 승인 실패, 잠김, 시간 초과 | 사용자에게 잠금 해제나 Touch ID 승인을 요청하고, 풀리면 한 번 다시 실행한다. 일회용 코드를 읽다 멈춘 실행이었으면 다시 실행할 때 비밀번호를 한 번 더 보낸다 |
  | 6 | 1Password로 못 하는 단계(항목에 없는 일회용 코드, 로그인 도중 다른 호스트로 이동, iframe이나 shadow root 안의 폼, 비밀번호 칸이 여럿이거나 새 비밀번호를 묻는 화면, 포커스를 받아도 읽기 전용인 입력 칸, https 아님, 로그인 폼 없는 HTTP 오류 응답) | 이유를 사용자에게 알리고 그 사이트 작업을 멈춘다. 사용자가 직접 로그인하기로 하면 AI 세션이 모두 끝나 공유 Chrome이 닫힌 뒤 이 디렉토리에서 `python3 login.py <사이트의 HTTPS 주소>`로 전용 로그인 창을 연다. 열려 있는 동안 모든 AI 세션이 막힌다. 창이 닫힌 뒤 그 사이트를 다시 열어 확인하고, 여전히 로그인 화면이면 그 사이트의 로그인은 세션 쿠키라 넘어오지 않는다고 알리고 다시 요청하지 않는다 |

  `logins.json`은 같은 호스트의 항목이 여럿일 때 고르는 데만 쓴다(`{"account": "<선택: 1Password 계정>", "sites": [{"host": "…", "item": "<항목 ID>", "title": "…"}]}`). 입력은 항목 자체의 URL 호스트가 페이지 호스트와 정확히 같을 때만 한다.

  도우미는 실행마다 1Password Touch ID를 한 번 요청한다. 승인은 그 실행에만 걸리고 다른 명령과 세션으로 번지지 않는다. 1Password는 이 도우미로만 읽고 `op`를 직접 실행하지 않는다. 직접 실행해도 도우미와 같은 Touch ID 창이 떠서 사용자가 구별하지 못하기 때문이다. `claude/settings.json`의 `permissions.deny`가 Claude Code에서 막고, Codex는 같은 목록을 `codex/hooks/permissions.py` 훅으로 적용한다.
- 요청 헤더 `baggage`가 있어야 열리는 화면은 `browser_set_baggage`로 값을 건 뒤 연다. 그 세션의 탭(나중에 연 탭과 팝업 포함)이 보내는 요청에만 붙고 다른 세션의 요청에는 붙지 않는다. 팝업의 첫 요청에는 빠질 수 있다. 다만 모든 세션이 HTTP 캐시 하나를 같이 쓰고, 캐시는 이 헤더를 구분하지 않는다. 그래서 캐시할 수 있는 응답은 이 헤더를 붙여 받은 것이 다른 세션에 가거나, 헤더 없이 받은 것이 이 세션에 올 수 있다. 다른 출처로 가는 fetch와 XHR은 이 헤더 때문에 CORS 사전 요청을 먼저 보내므로 그 서버가 이 헤더를 허용해야 한다. 모든 호스트로 가므로 비밀 값을 넣지 않는다. 값은 출력할 수 있는 ASCII 문자만 받는다. 확인을 마치면 빈 값으로 지운다.
- 같은 연결에서는 도구 하나가 끝나면 다음 명령을 보낸다. 이동 후 문서를 읽을 때만 최종 주소와 대상 요소를 확인한 뒤 평가한다. 전환 중 관측과 정해진 시각은 유지한다. 평가 도중 문서가 바뀌면 현재 상태를 확인하고 쓰기를 자동 반복하지 않는다.
- 스크린샷은 탭과 대상을 확인하고 산출물 폴더의 상대 파일명으로 저장한다. 반환된 실제 경로, 이미지 형식과 디코딩을 확인한다. 해상도와 범위를 유지하고 경고 출력은 이미지와 분리한다.
- 로컬 HTML 미리보기는 필요한 파일만 담은 폴더로 `python3 -I -B -u -m http.server 0 --bind 127.0.0.1 --directory <전용 폴더>`를 실행한다. 출력된 포트를 쓰고 검증 뒤 서버를 닫는다. 파일 접근 자체를 검증할 때는 이 방식으로 대체하지 않는다. `file://` 제한과 `~/.claude/lib/codex.md`의 화면·포커스 조건을 지킨다.

## 창 없는 기본 연결 설치

이 디렉토리에서 `npm ci --ignore-scripts` 후 `python3 install.py --headless`를 실행한다. 사용자 launchd 서비스 `local.codex-playwright-ai-teddy`가 8934 포트로 수신한다. Claude Code에는 `claude mcp add --transport http --scope user ai-teddy http://127.0.0.1:8934/mcp`로 등록하고 `/chrome` 메뉴의 Enabled by default를 끈다(`~/.claude.json`의 `claudeInChromeDefaultEnabled`가 `false`). 그러면 `--chrome`이나 환경 변수 `CLAUDE_CODE_ENABLE_CFC=1` 없이 시작한 세션은 개인 Chrome에 연결하지 않는다. 실제 브라우저는 첫 도구 호출 때 시작한다. 전용 프로필은 `~/.local/share/codex-playwright/ai-teddy/profile`에 보관하며 사이트의 로그인 유효기간 동안 다음 작업에서도 사용한다. 설치는 이 프로필의 비밀번호 저장, 유출 검사와 자동 완성을 `headless-preferences.json`대로 끈다. 도우미가 입력한 비밀번호가 프로필에 남지 않게 하려는 설정이다. `node headless-verify.mjs`로 별도 임시 프로필에서 로그인 유지, 동시 세션의 탭 분리와 종료, 세션별 `baggage` 헤더(팝업과 잘못된 값 거절 포함), 요소를 지정한 `browser_evaluate`를 검증할 수 있다. 공유 Chrome은 마지막 세션이 끝나면 닫히고, 다시 뜰 때 만료 시각이 없는 세션 쿠키는 사라진다.

## 기존 개인 Chrome 확장 연결 (8932)

아래 내용은 이전 연결을 사용하는 세션의 유지보수용이다.

1. 사용할 Chrome 프로필에 [Microsoft Playwright Extension](https://chromewebstore.google.com/detail/playwright-extension/mmlmfjhmonkocbjadbfplnigmagldckm)을 설치한다. 백그라운드 연결에는 확장 0.5.0 이상과 Chrome 158.0.8127.2 이상이 필요하다.
2. 이 디렉토리에서 `npm ci --ignore-scripts`를 실행한다. 버전과 의존성 무결성은 `package-lock.json`으로 고정한다.
3. 확장 아이콘의 Manage clients 페이지에서 토큰을 확인한다. 영구 설치 경로인 `~/git/mac-setup/codex/playwright`에서 `python3 install.py --profile Default`를 실행하고 비밀번호 입력 칸에 토큰 값만 붙여 넣는다. 임시 worktree에서 설치하면 서비스가 임시 경로를 계속 참조하므로 사용하지 않는다. 토큰은 셸 명령 인자나 Git에 넣지 않는다.
4. Codex 설정에 아래 연결을 추가한다. 새 연결이 검증되면 기존 `chrome-devtools` 서버를 비활성화한다. 이미 실행 중인 Chrome 공유 서버는 다른 세션이 사용하므로 강제로 종료하지 않는다.

```toml
[mcp_servers.playwright]
url = "http://127.0.0.1:8932/mcp"
startup_timeout_sec = 60
tool_timeout_sec = 90
```

서버는 `127.0.0.1`에만 바인딩하며 launchd가 로그인 시 실행하고 예기치 않은 종료 뒤 다시 실행한다. 토큰은 `~/Library/LaunchAgents/local.codex-playwright-performance.plist`에 사용자만 읽고 쓸 수 있는 권한(0600)으로 저장된다. 해당 파일과 `launchctl print`의 환경 변수 출력은 공유하지 않는다. 설치 명령은 로드된 서비스를 덮어쓰지 않는다. 기존 8931 서비스와 연결은 전환 중 유지하며 새 세션은 8932를 사용한다.

서버 프로세스만 공유한다. `--shared-browser-context`를 켜면 확장 연결까지 합쳐져 세션별 탭 소유권의 경계가 달라지므로 사용하지 않는다. 각 세션은 자신의 탭을 열고 닫으며 다른 세션의 탭을 조작하지 않는다. 로그인 쿠키는 같은 Chrome 프로필을 사용하므로 공유된다.

HTTP 엔드포인트에는 별도 인증이 없으므로 같은 머신의 로컬 프로세스도 접근할 수 있다. 확장 토큰은 서버와 Chrome 확장 사이의 연결 인증이다.

토큰으로 연결한 새 클라이언트는 확장 연결 페이지에서 시작한다. `--background`로 사용자의 활성 탭과 포커스를 유지한다. 도구 실행 중에만 해당 페이지에 focus emulation을 적용하고 마지막에 해제한다. 작업 탭은 확인을 마치면 닫는다. 사용자에게 남길 탭은 `browser_keep_tab(keep=true)`로 표시해야 종료와 유휴 정리 후에도 남는다. 이 표시는 탭을 앞으로 가져오지 않는다. 다른 사용자 탭을 자동 정리 대상으로 등록하지 않는다.

로컬 HTML은 Playwright의 기본 설정에서 `file://`로 탐색할 수 없다. 검증할 파일 디렉토리만 loopback HTTP 서버로 제공하고 검증 후 서버를 닫는다. 완성된 로컬 리포트의 최종 표시는 승인된 macOS 파일 열기 경로를 사용한다. 이 용도로 전역 파일 접근 제한을 해제하지 않는다.

## 상태 확인과 인증 변경

- `node verify.mjs http://127.0.0.1:8932/mcp`는 실제 Chrome에서 세 클라이언트의 클릭, 탭과 파일 분리, 독립 종료와 재연결을 검증한다. 로컬 시험 페이지와 작업 탭은 끝나면 닫는다.
- 서비스 이름: `local.codex-playwright-performance`
- 로그: `~/.local/share/codex-playwright/performance-server.log`
- 토큰을 교체하면 새 토큰으로 설치 명령을 다시 실행한다.
- 사이트 로그인 만료와 확장 토큰은 별개다.
- 전환 취소 시 아직 실행 중인 8931 서비스로 URL을 되돌린다. 서비스 종료는 활성 세션이 없음을 확인한 뒤 `launchctl bootout gui/$(id -u)/local.codex-playwright-performance`로 수행한다.

## 성능 제한과 동작

| 항목 | 적용 |
|---|---|
| 1. 백그라운드 클릭 | 승인된 페이지 CDP 세션에 실행 중 focus emulation, 종료 시 해제 |
| 2. 잔류 작업 탭 | 세션 종료와 유휴 회수 때 생성한 탭만 정리, keep 표시 보존 |
| 3. 요청 기록 | 탭당 최신 500개와 생략 안내 |
| 4. 평가 대기 | 기본 추가 대기 없음, 반환 Promise는 await |
| 5. 큰 DOM | 자동 스냅샷 없음, 명시적 snapshot의 큰 결과는 파일 |
| 6. 파일과 서버 로그 | 자동 산출물 64 MiB 정리 기준, 7일 보관, 로그 4 MiB 순환 |
| 7. 이벤트 | 탭당 최신 1,000개와 생략 안내 |
| 8. 콘솔 | 100ms 묶음 쓰기, 대기 1,000개, 메시지 8 KiB, 파일 8 MiB 제한 |
| 9. 탭 헤더 | 일반 응답은 현재 탭 조회, 명시적 탭 목록은 전체 갱신 |
| 10. WebMCP | 자동 탐색 비활성화 |
| 11. 관련 없는 네트워크 | 추가 완료 대기는 waitForSettled=true로 선택 |
| 12. 스크린샷 | CSS 해상도 기본, 사전 계산 800만 픽셀 초과 거부 |
| 13. 반환값 | 페이지에서 직렬화 예산 8 MiB, 10만 값, 깊이 30, 인라인 64 KiB |
| 14. 동시 작업 | 전역 4개 실행과 32개 대기, 세션당 1개 실행, 대기 취소 지원 |
| 15. 연결 | 생성 중 연결을 포함해 최대 16개 |
| 16. 확장 리스너 | 공식 소유권 필터 유지, 연결 상한과 유휴 회수로 비용 제한 |
| 17. 유휴 | 마지막 도구 완료 후 30분, 다음 호출에서 재연결 |
| 18. 생존 확인 | 15초 간격, 응답 여유 30초, 완료와 종료 시 타이머 정리 |
| 19. 시간 제한 | 탐색 45초, 평가 40초, Codex 도구 90초 |
| 20. 기존 DevTools | retire-when-idle 등록 후 마지막 연결이 끝날 때만 종료 |

`browser_evaluate`는 Map, Set, Error를 명시적인 JSON 구조로 변환한다. 순환 참조는 `[Circular]`로 표시한다. 그 밖의 사용자 정의 객체는 일반 JSON으로 변환해서 반환해야 한다. 직렬화 예산은 문자열 이스케이프의 최악 크기를 포함해 보수적으로 계산한다. 평가 시간 초과는 페이지에서 이미 시작한 부수 효과의 취소를 보장하지 않는다.

클릭 후 별도 API나 화면 변경을 기다려야 하면 `browser_wait_for`, 명시적 await 또는 `waitForSettled=true`를 사용한다. 큰 스냅샷은 `target`과 `depth`로 좁힌다. 페이지 JavaScript는 `browser_evaluate`로 실행하며, 공유 Node 프로세스 안에서 임의 코드를 실행하는 `browser_run_code_unsafe`는 제공하지 않는다.

파일 정리는 자동 산출물 디렉토리에만 60초 간격으로 적용하며, 최근 60초 파일과 사용자가 명시적으로 지정한 결과 파일은 지우지 않는다. 따라서 64 MiB는 순간적인 하드 디스크 상한이 아니다. 서버 로그는 launchd의 열린 파일을 유지하려고 같은 inode를 비우며 이전 로그는 보존하지 않는다. 단일 Node 이벤트 루프와 공식 확장의 세션별 리스너 비용 자체가 없어지는 것은 아니다.

런타임 보완은 고정된 `playwright-core` 소스의 SHA-256을 확인하고 메모리에서만 적용한다. 의존성을 올리면 검토 전까지 시작을 거부한다. 서명된 Chrome 확장 파일과 node_modules 원본은 수정하지 않는다.

검증: `node --test runtime.test.mjs login-1password.test.mjs`, `node headless-verify.mjs`, `python3 verify-server.py verify.mjs performance-verify.mjs`, `python3 verify-server.py --lifecycle lifecycle-verify.mjs`. 시험 서버는 기존 서비스의 토큰을 프로세스 환경으로만 전달하고 시험 종료 후 자신이 만든 프로세스를 종료한다. lifecycle 검증에서만 연결 상한 2개와 유휴 2초를 사용한다.

공식 근거: [HTTP 공유 서버](https://github.com/microsoft/playwright-mcp#standalone-mcp-server), [확장 토큰과 탭 소유권](https://github.com/microsoft/playwright/blob/main/packages/extension/README.md).
