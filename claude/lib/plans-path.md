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
- 저장한 뒤 `open {절대경로}`로 브라우저에 띄우고, 채팅에 절대경로를 알린다.

## 예

여러 레포에 걸치는 작업

```
~/plans/payout-automation/notes/plan.md           전체 계획
~/plans/payout-automation/notes/decisions.md
~/plans/payout-automation/payments-api/grpc-servicer-plan.md
~/plans/payout-automation/mobile-bff/bff-plan.md
```
