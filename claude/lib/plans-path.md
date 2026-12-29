## cmux 세션 이름

- Claude Code와 Codex에서 사용자가 직접 맡긴 작업을 시작하거나 다른 작업으로 바꿀 때 `CMUX_SURFACE_ID`가 있으면 메인 대화가 먼저 현재 터미널 탭 이름을 지정한다. 하위 에이전트와 백그라운드 작업은 부모 이름을 그대로 쓴다. 같은 작업의 후속 질문, 단계 전환과 세션 재개 때는 이미 정한 이름을 유지한다.
- 주 작업의 Linear 카드가 있으면 원문에서 제목을 확인하고 `~/.local/bin/cmux-session '짧은 작업명' --card 'Linear 카드 제목'`을 실행한다. 카드가 나중에 정해져도 그때 적용한다. 참고로 언급한 카드는 제외한다. 카드 제목이 없으면 요청에서 대상을 알아볼 수 있는 작업명을 정해 `~/.local/bin/cmux-session '짧은 작업명'`을 실행한다. 명령이 출력한 이름이 세션 이름이다.
- 이 명령은 같은 제목의 다른 탭이 있으면 작업명을 붙여 현재 탭만 바꾼다. 탭을 선택하거나 포커스를 옮기지 않는다. Codex에서는 cmux 소켓에 접근하도록 이 명령을 처음부터 권한 확장으로 실행한다.
- 사용자가 볼 로컬 문서(질문, 설명, 보고서 등)는 첫 화면 맨 위에 `cmux 세션`과 실제 탭 이름을 표시한다. HTML은 열지 않고 저장만 할 때도 아래 HTML 파일 절을 따른다. 제품 화면, 외부에 보낼 문서, 코드와 기계가 읽는 파일은 제외한다.

## 저장 경로

산출물은 `~/plans` 아래에 둔다.

```
~/plans/{작업명}/{레포}/
~/plans/{작업명}/notes/
```

## 경로 칸

`{작업명}`은 여러 레포에 걸쳐도 작업 하나당 하나다. kebab-case로 쓰고 이슈 ID가 있으면 `abc-123-payout-rounding`처럼 앞에 붙인다.

- `{레포}`: 그 레포에 들어갈 변경을 다루는 산출물. 이름은 `basename $(dirname $(git rev-parse --path-format=absolute --git-common-dir))`
- `notes`: 어느 레포에도 매이지 않는 산출물. 둘이 여기 온다. 레포를 하나도 안 건드리는 작업(조사·문서·발표 준비), 그리고 여러 레포에 걸쳐 하나로 써야 하는 것(전체 계획·결정 기록).

## HTML 파일

- 호출한 쪽이 경로를 정했으면 그쪽을 쓴다. `mkdir -p`로 디렉토리를 먼저 만든다.
- 같은 경로에 파일이 있으면 `{이름}.{YYYYMMDD}.bak.html`로 백업한다. 백업과 덮어쓰기에 쓰는 복사는 `/bin/cp -f`로 한다.
- cmux에서 사용자에게 보여 줄 로컬 HTML을 만들거나 갱신하면 UTF-8로 저장한 뒤 화면을 확인하거나 열기 전에 `~/.local/bin/cmux-session --html "{절대경로}"`를 실행한다. 현재 탭 이름이 본문 첫 줄과 브라우저 제목 앞에 한 번씩 표시되는지 확인한다. 작성한 세션에서 처리하고 다른 세션의 기존 문서를 단순히 열 때는 출처를 바꾸지 않는다. 명령이 실패하면 확인한 세션 이름을 직접 넣고 오류를 알린다.
- 저장한 뒤 `open {절대경로}`로 브라우저에 띄우고 채팅에 절대경로를 알린다.

## 예

여러 레포에 걸치는 작업

```
~/plans/payout-automation/notes/plan.md           전체 계획
~/plans/payout-automation/notes/decisions.md
~/plans/payout-automation/payments-api/grpc-servicer-plan.md
~/plans/payout-automation/mobile-bff/bff-plan.md
```
