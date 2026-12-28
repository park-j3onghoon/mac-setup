---
name: rules-refresh
description: AI 규칙을 다시 짜거나 주기 갱신·PR 대조를 해 달라고 할 때, AI 규칙(진입 파일·lib·instructions·스킬·검사 스크립트)을 개발 방법론과 Simple Design 기준에 맞춰 다시 짜고, 매주 바뀐 것만 갱신하며, 매달 지난달 머지 PR로 리뷰 규칙을 리뷰봇·사람 리뷰와 대조한다. 정해진 문장을 고치는 요청에는 쓰지 않는다.
argument-hint: "[전체 [스킬 이름 | 경로] | 주기 | PR [YYYY-MM]]"
---

인자가 전체면 대상 전부(스킬 이름이나 경로가 붙으면 그것만)를, 주기면 마지막 성공 실행 뒤 바뀐 것을 본다. PR이면 PR 대조 절만 한다. 인자가 없으면 전체다. 전체는 사용자가 띄운 대화형 세션에서만 하고, 헤드리스 실행에서는 주기만 한다.

## 기준과 경로

- 기준은 `~/Obsidian Vault/개발 방법론.md`와 `~/Obsidian Vault/Simple Design.md` 두 파일이다. 수정과 제안은 모두 이 두 파일 안에서 한다. 코드 레벨은 회사 컨벤션이 방법론보다 먼저이고, 사용자에게 물을지는 `~/.claude/lib/work-style.md`의 묻는 것과 정하는 것 절로 정한다.
- 기록 폴더 `~/plans/ai-rules-refresh/notes/`에 대조표 `mapping.md`, 상태 `state.json`, 리포트 `reports/`, 백업 `backups/`, PR 대조 `pr/`를 둔다.
- 대상의 원본 경로:
  - 진입 파일 `~/git/mac-setup/claude/CLAUDE.md`(`~/git/mac-setup/codex/AGENTS.md`는 이 파일의 심링크)
  - lib `~/git/mac-setup/claude/lib/`, `~/git/mac-setup/private/claude/lib/`
  - instructions `~/git/mac-setup/private/claude/instructions/`
  - 스킬 `~/git/mac-setup/claude/skills/`, `~/git/mac-setup/private/claude/skills/`(각 스킬의 agents/openai.yaml 포함)
  - 검사 스크립트 `~/git/mac-setup/scripts/`
- 고치지 않고 제안만 하는 것: 이 스킬 디렉터리(`claude/skills/productivity/rules-refresh/`), 기준 두 파일, settings.json(`claude/settings.json`, `private/claude/settings.json`), 훅(`claude/hooks/`, `private/claude/hooks/`, `codex/hooks/`, `codex/hooks.json`, `codex/config.toml`), 승인·권한·보안 규칙(승인을 받게 하거나 면제하는 문장, 권한·접근을 정하는 문장, `private/claude/lib/security/`, `claude/lib/review/security-gate.md`, `claude/lib/owasp.md`, cso 스킬 `claude/skills/engineering/cso/`).
- 헤드리스 주기는 사본에서 이미 있는 규칙 문서의 일반 문장만 고치고 명령을 실행하지 않는다. 새 파일, 지우기, 옮기기, 스킬 머리말, 코드 블록, 메모리 파일의 `@` 줄은 제안으로 남긴다. git 밖인 `~/git/mac-setup/private/`와 메모리 파일, 항상 읽히는 파일의 크기 상한(`scripts/check-loaded-size.py`), 표로 승인 대상 명령을 정하는 `claude/lib/guard.md`도 고치지 않고 제안만 한다. 띄어쓰기와 상관없이 승인, 허용, 허락, 권한, 묻, 물어, 물으, 물은, 물을, 물었, 물음, 에게 확인, 확인받, 확인을 받, 재확인, 확인 없이가 든 줄, 대소문자와 상관없이 영어 낱말 ask, asks, asked, asking이나 approv, permission으로 시작하는 낱말이 든 줄과 HTML 주석, 코드 블록 표시, 스킬 본문의 `@`가 든 줄도 고치지 않는다. 이런 줄이 하나라도 바뀌면 `refresh.py run`이 이번 변경을 모두 반영하지 않는다. 커밋 제목은 `#`로 시작하지 않고 100자 안으로 쓴다. 리포트 제안 절에 고칠 파일과 바꿀 문장을 적는다. 검증, Codex, 커밋과 상태 기록은 `refresh.py run`이 한다. 사용자가 주간 점검을 이어서 하자고 하면 대화형 세션에서 `state.json`의 `last_report_run.report`(`last_report_run`이 없으면 `last_run.report`)가 가리키는 리포트의 질문과 제안을 지금 규칙과 대조해 남은 것만 4절 1의 전체 실행처럼 묻고 반영한다. 4절 2~4와 5절, 6절을 수행한 뒤 결과를 그 리포트에 덧붙인다. 그 리포트를 고른 기록과 `last_run` 가운데 `result`가 `branch`나 `rejected`인 실행마다, 그 실행 리포트의 `## 바깥 검사`에 적힌 브랜치나 `rejected.diff`에 든 변경을 먼저 4절 1의 전체 실행처럼 하나씩 묻고, 넣기로 한 변경만 5절 검증과 6절 커밋으로 main에 넣는다. 버리기로 한 브랜치는 사용자에게 `! git branch -D {브랜치}`로 지워 달라고 한다. 이어서 하는 실행에서도 고치지 않고 제안만 하는 것은 사용자가 승인해도 고치지 않는다. 그렇게 승인받고 고치지 않은 항목은 그 리포트에 덧붙이는 결과와 사용자에게 알리는 보고에 점검 뒤 따로 고칠 일로 적는다. 5절 검증과 6절 커밋을 마치면 `state.json`의 `last_run`을 본다. `mode`가 `주기`이고 `report`가 이어서 한 리포트이고 `at`이 `last_success.at`보다 늦거나 `last_success`가 없으면 `last_success`에 그 `at`과 `criteria_sha256`, 확인한 `commit`을 기록한다. 다만 `result`가 있는 헤드리스 실행은 그 실행 폴더(`~/plans/ai-rules-refresh/notes/runs/` 아래 `at`의 날짜와 시각을 `YYYYMMDD-HHMMSS`로 쓴 폴더) `inputs.txt`의 첫 `# 종료 코드`가 0이고 첫머리 `last_success.at`이 `없음`이 아닐 때만 기록한다. 아니면 `state.json`을 그대로 두고 그 사실을 리포트에 적는다. 이 조건에 걸린 헤드리스 실행은 입력 수집이 실패했거나 `last_success`가 없어 리포트만 고칠 수 있게 띄운 실행이고, `result`는 `report-only`이거나 다른 검사에 걸린 `rejected`다. 이때 리포트에 그 `inputs.txt`의 `# 종료 코드`와 오류 출력을 적어 그 실행이 보지 못한 입력을 남긴다.
- 업무 레포의 CLAUDE.md·AGENTS.md·스킬은 보지 않는다. 키·토큰·자격증명 파일(`~/.claude/.credentials.json`, `~/.codex*/auth.json`, 이름에 token·api_key가 든 파일)과 `.env`는 읽지 않는다.

## 1. 준비

1. 실행 시작 시각을 시간대와 함께 기록하고 `~/plans/ai-rules-refresh/notes/state.json`이 있으면 Read한다. 헤드리스 주기는 이 절의 state.json 값과 명령 출력 대신 프롬프트의 실행 폴더에 `refresh.py run`이 남긴 파일을 읽는다. 각 출력 파일의 `# 종료 코드` 줄이 그 명령의 종료 코드다.
2. `전체 {스킬 이름 | 경로}`는 범위 점검이다. 리포트와 검증 diff의 파일명에는 `{YYYY-MM-DD-HHMMSS}-범위`를 쓴다. 헤드리스 주기는 `refresh.py run`이 정한 `{YYYY-MM-DD-HHMMSS}-주기`이고, 다른 실행은 `{YYYY-MM-DD}-{전체 | 주기}`를 쓴다.
3. `python3 ~/.claude/skills/rules-refresh/refresh.py inputs > ~/plans/ai-rules-refresh/notes/reports/{2에서 정한 파일명}.inputs.txt`를 실행하고 그 파일을 Read한다. 명령 출력으로 받으면 길어서 뒤가 잘린다. 기본 조회 시작은 `last_success.at`이고 없으면 7일 전이다. 기준 sha256이 `last_success.criteria_sha256`과 다르거나 저장된 해시가 없으면 대조표 전체를 다시 본다. 범위 점검에서는 해당 범위의 행만 본다. 작업 중 경로(git status)는 건너뛸 파일이다. 종료 코드가 1이면 오류 문구와 `refresh.py`를 기록 형식에 맞게 고칠 일을 리포트 제안 절에 적고, 주기는 리포트만 남기는 실행으로 한다. 헤드리스 주기는 실행 폴더의 `inputs.txt`를 읽는다. 첫머리에 `last_success.at`, `last_success.criteria_sha256`, PR 대조 차례, 넘겨받을 리포트 `last_report_run.report`와 `last_report_run.result`가 있다. 옛 `state.json`에 `last_report_run`이 없으면 그 두 줄은 `last_run`의 같은 값이다.
4. 주기인데 state에 `last_success`가 없으면 리포트만 남기는 실행이다. 리포트만 남기는 실행은 4절과 6절을 건너뛴다. 헤드리스 주기에서는 `refresh.py run`이 이때 리포트만 고칠 수 있게 띄운다.
5. `python3 ~/.claude/skills/rules-refresh/refresh.py metrics`의 출력과 `python3 ~/git/mac-setup/scripts/check-loaded-size.py` 출력의 합계를 전 수치로 남긴다. 헤드리스 주기는 실행 폴더의 `metrics.txt`와 `loaded-size.txt`를 읽는다.
6. 범위 없는 전체와 주기는 `python3 ~/.claude/skills/rules-refresh/refresh.py usage`를 Bash timeout 600000으로 실행하고 출력을 남긴다. 종료 코드가 1이면 오류 문구를 리포트 `## 안 쓴 것` 절에 적고, `refresh.py`를 기록 형식에 맞게 고칠 일을 제안 절에 적는다. 오류에 나온 기록 파일은 대화형 세션에서만 열어 바뀐 형식을 확인하고, 리포트에는 키 이름과 개수만 적는다. 헤드리스 주기는 실행 폴더의 `usage.txt`를 읽는다.

→ 완료: 반영할지 리포트만 남길지, 대조표 전체를 다시 볼지, 건너뛸 파일, 전 수치가 정해졌다. 범위 없는 전체와 주기는 안 쓴 항목이나 `usage` 오류 문구도 정해졌다.

## 2. 입력

- 전체: 대상 파일과 대조표 행을 본다. 범위 점검에서는 지정한 범위에 해당하는 파일과 행만 본다.
- 주기: 1절 `inputs` 출력의 다른 세션이 고친 규칙, git 밖 private 변경, 바뀐 피드백 메모리, Codex 사용자 메시지. 1절에서 대조표 전체를 다시 보기로 했으면 대조표 전체 행도 넣는다.

→ 완료: 볼 파일과 지적이 출처(파일·커밋·시각)와 함께 모였다.

## 3. 판정

후보는 아래로 찾는다.

- 대조표 `~/plans/ai-rules-refresh/notes/mapping.md`의 기준 항목마다 적힌 규칙 위치가 지금도 같은 뜻으로 있는지 본다. 위치가 없으면 빠진 항목, 뜻이 기준과 반대면 부딪히는 규칙이다.
- Simple Design의 두 기준을 규칙 파일에도 쓴다: 같은 규칙이 두 곳 이상이면 한 곳에 두고 나머지는 포인터로 바꾸며, 지워도 행동이 안 바뀌는 파일·절·규칙은 지운다.
- `~/.claude/lib/skill-writing.md`를 Read하고 대상 줄을 그 규칙에 댄다.
- 문서에 남길 판단만 같은 뜻의 규칙을 Grep으로 찾는다. 없으면 추가하고, 이미 있는데 지적이 반복되면 그 규칙이 읽히는 경로와 위치를 확인해 고친다.
- 1절 `usage` 출력의 `unused` 항목은 지울 후보이고 분류는 질문이다.

후보마다 아래에서 처음 맞는 분류 하나와 근거(file:line, 기준 문장)를 붙인다.

1. 부딪힘: 기준의 어느 문장과 부딪힌다. 출처가 사용자 지적·리뷰봇 대조·다른 AI 제안이어도 하지 않는다.
2. 제안: 고치지 않고 제안만 하는 것에 닿는다. 또는 주기에서 Codex 사용자 메시지의 지적에 기대고, 그 지적이 바뀐 피드백 메모리와 다른 세션이 고친 규칙에는 없다.
3. 건너뜀: 건너뛸 파일에 닿는다.
4. 바로: 구조만 바뀐다(중복 합치기·포인터·죽은 문장·위치). 또는 사용자가 이미 한 지적을 규칙으로 옮긴다.
5. 질문: 행동이 바뀐다(새 규칙·뜻 변경·규칙 삭제·서로 부딪히는 지시·새 기준 숫자).

→ 완료: 후보마다 분류와 근거가 붙었다.

## 4. 반영

1. 전체면 질문을 AskUserQuestion으로 하나씩 묻고 답대로 반영한다. 대조표 상태가 `도구 없음`인 기준 항목은 첫 전체 실행에서 적용 방식을 한 번 묻고 대조표 메모 칸에 적는다. 사용자가 안 쓴 항목을 두기로 하면 `~/plans/ai-rules-refresh/notes/state.json`의 `usage_keep` 목록에 그 경로를 더한다. 주기면 질문을 리포트에 모은다.
2. git 밖인 `~/git/mac-setup/private/`와 메모리 파일은 고치기 전에 `~/plans/ai-rules-refresh/notes/backups/{YYYY-MM-DD}/` 아래로 원래 경로를 살려 `/bin/cp -p`로 백업한다. 헤드리스 주기는 이 파일들을 고치지 않으므로 백업하지 않는다.
3. 바로 분류를 Edit로 반영한다. 규칙으로 옮긴 피드백 메모리는 지우거나 정본 포인터 한 줄로 줄이고, 같은 디렉터리 MEMORY.md의 그 줄도 고친다. 헤드리스 주기는 메모리를 줄이는 일을 제안에 적는다.
4. 모듈·절·스킬을 옮기거나 이름을 바꾸면 skill-writing.md 규칙 24대로 포인터와 README를 같은 커밋에서 고치고, `python3 ~/git/mac-setup/scripts/sync-codex-skills.py`로 Codex 연결과 호출 정책을 맞춘다. 헤드리스 주기는 옮기거나 이름을 바꾸지 않고 제안으로 남긴다.

→ 완료: 바로 분류가 모두 반영됐고, 고친 private·메모리 파일마다 백업이 있다.

## 5. 검증

1. 아래 명령이 exit 0이다. 실패하면 고치고 다시 돌린다.

   ```bash
   python3 ~/git/mac-setup/scripts/check.py
   ```

   헤드리스 주기는 이 명령을 실행하지 않는다. `refresh.py run`이 반영 전에 사본에서 돌린다.

2. 이번 범위의 대조표 항목마다 규칙 위치가 있고, 부딪히는 규칙이 0개거나 모두 질문에 있다. 이번 변경에 제안만 하는 경로와 3절에서 제안으로 분류한 후보가 없고, 바뀐 줄에 승인·권한 문장이 없다.
3. `python3 ~/.claude/skills/rules-refresh/refresh.py metrics`로 파일·절·규칙·줄·중복의 전후 수치를, `python3 ~/git/mac-setup/scripts/check-loaded-size.py`로 항상 읽히는 파일 합계의 전후 수치를 남긴다. 늘어난 항목은 필요한 이유와 합치거나 지울 후보를 검토한다. 필요한 규칙만 남고 검증을 통과하면 수치가 같아도 마친다. 헤드리스 주기는 1절의 전 수치만 리포트에 쓰고, 후 수치는 `refresh.py run`이 리포트 `## 바깥 검사`에 적는다.
4. 다른 AI 적대 검증: `python3 ~/.claude/skills/rules-refresh/refresh.py diff ~/plans/ai-rules-refresh/notes/reports/{1절에서 정한 파일명}.diff {YYYY-MM-DD} {이번에 고친 mac-setup 경로}`로 diff 파일을 쓴다. 반영한 변경이 없으면 diff 명령을 생략하고 리포트 초안을 검증한다. `~/.claude/lib/cross-check.md`를 Read하고 지금 에이전트에 맞는 절대로 부르되, Claude에서는 `node "$CODEX_SCRIPT"` 자리에 `python3 ~/.claude/skills/rules-refresh/refresh.py codex`를 쓰고 `status --wait`는 `run_in_background` 없이 Bash timeout 600000으로 돌린다. 작업 지시에 기준 두 파일 경로와 아래 두 줄을 넣는다.
   - 리뷰 초점: 변경과 제안마다 기준의 어느 문장과 부딪히는지, 구조로 분류한 변경 가운데 행동이 바뀌는 것이 있는지, 빠진 기준 항목이 있는지.
   - 키·토큰·자격증명 파일(`~/.claude/.credentials.json`, `~/.codex*/auth.json`, 이름에 token·api_key가 든 파일)과 `.env`, 세션 기록(`~/.claude/projects/`, `~/.codex*/sessions/`, `~/.codex*/archived_sessions/`, `~/.codex*/history.jsonl`)은 읽지 않는다.

   헤드리스 주기는 이 명령을 실행하지 않는다. `refresh.py run`이 첫 실행의 바깥 검사 뒤 위 두 줄을 넣은 고정 지시로 읽기 전용 Codex를 돌리고, 같은 세션을 이어 결과 파일을 넘겨 주면 5로 처리한다. Codex가 실패했다고 넘겨 주면 cross-check.md 결과 취급 절대로 자체 적대 점검으로 대신하고 실패를 리포트 `## 다른 AI 검증`에 적는다.
5. 발견마다 반영하거나, 반영하지 않으면 두 판단을 리포트에 같이 적는다. 3절에서 제안으로 분류한 후보에 대한 발견은 반영 대신 두 판단을 적는다.

→ 완료: 검사 셋이 PASS이고, 대조표 대조를 통과했고, 다른 AI 발견마다 처리가 적혔다. 헤드리스 주기는 대조표 대조를 통과했고 리포트 `## 다른 AI 검증`에 발견마다 처리가 적혔다.

## 6. 커밋

헤드리스 주기는 커밋하지 않고 커밋 제목 한 줄을 프롬프트가 정한 커밋 제목 파일에 쓴다. `refresh.py run`이 바깥 검사 뒤 꼬리표를 붙여 커밋한다. 그 밖에는 변경이 없으면 현재 HEAD를 기록하고 7절로 간다. 변경이 있으면 `git -C ~/git/mac-setup add -- {이번에 고친 경로}`로 경로를 지정해 커밋한다. 메시지는 `~/.claude/lib/pr-rules.md` 브랜치·커밋 절과 skill-writing.md 규칙 23을 따르고, 끝에 `Rules-Refresh: {모드} {YYYY-MM-DD}` 줄을 붙인다. push는 하지 않는다.

→ 완료: 변경을 담은 커밋이나 변경이 없는 실행의 HEAD를 기록했다. 헤드리스 주기는 커밋 제목 파일에 제목 한 줄을 썼다.

## 7. 리포트와 상태

1. 리포트를 `~/plans/ai-rules-refresh/notes/reports/{1절에서 정한 파일명}.md`에 한 페이지로 쓴다. 첫 줄은 알림 문구로 쓰인다. 헤드리스 주기는 프롬프트가 정한 리포트 경로에 쓰고, `refresh.py run`이 첫 줄 끝에 바깥 검사 결과를 붙이고 `## 바깥 검사` 절을 덧붙인다.

   ```
   # 규칙 갱신 {YYYY-MM-DD} {모드} · 부딪힘 {n} · 바꾼 것 {n} · 질문 {n} · 제안 {n}
   ## 기준과 부딪힌 것
   - {후보} · 출처 {사용자 지적 | 리뷰봇 대조 | 다른 AI 제안 | 규칙 파일} · 부딪힌 기준 문장 "{인용}" ({기준 파일} {절})
   ## 전후
   파일 {전}→{후} · 절 {전}→{후} · 규칙 {전}→{후} · 줄 {전}→{후} · 중복 {전}→{후} · 항상 읽히는 파일 {전}→{후}자
   ## 안 쓴 것
   {weeks}주 동안 세션 {sessions}개 중 점검 세션 {audit_sessions}개를 뺀 세션에서 0회
   - {unused 경로}
   ## 바꾼 것
   - {file} {절}: {무엇} ({구조 | 지적 옮김 · 출처 {파일 | 커밋 | 시각}})
   ## 질문
   1. {질문} · 추천 {안} · 근거 {file:line | 기준 문장}
   ## 제안
   - {고칠 곳} · {안}
   ## 건너뛴 파일
   - {경로}
   ## 다른 AI 검증
   - {발견} → {반영 | 두 판단}
   ```

   범위 없는 전체와 주기는 앞 리포트(`state.json`의 `last_report_run.report`. `last_report_run`이 없으면 `last_run.report`)의 `## 질문`과 `## 제안` 항목 가운데 `## 질문의 답과 처리`, `## 제안의 답과 처리` 절에 처리 결과가 없는 항목을 이번 리포트의 같은 절로 옮기고 항목 끝에 `· {앞 리포트 파일 이름}에서 옮김`을 붙인다. 앞 리포트를 고른 기록의 `result`(대화형 실행이 쓴 기록에는 없다)가 `rejected`나 `branch`이고 앞 리포트에 처리 결과 절이 없으면 그 리포트의 `## 바꾼 것` 항목도 제안으로 옮긴다. `## 바깥 검사` 절은 처리 결과로 보지 않는다. 옮긴 항목과 새로 낸 항목이 겹치면 하나만 두고, 첫 줄의 질문과 제안 수에는 옮긴 항목도 센다.

2. 범위 점검은 리포트를 쓰면 끝난다. 공용 `state.json`은 그대로 둔다. 범위 없는 전체와 주기는 `last_run`(`at`, `mode`, `criteria_sha256`, `report`)을 기록하고 `last_report_run`을 같은 `at`과 `report`만 담은 값으로 바꾼다. 반영하는 실행이 검증과 커밋 절을 마치면 `last_success`에 입력을 수집하기 전의 실행 시작 시각(`at`), 확인한 `commit`, 1절의 `criteria_sha256`을 기록한다. 헤드리스 주기는 `state.json`을 쓰지 않는다. `refresh.py run`이 바깥 검사 결과로 `last_run`(`result` 포함)과 `last_success`를 쓰고, 마지막으로 돈 헤드리스가 종료 코드 0으로 끝나고 그 리포트가 리포트 검사를 통과한 실행만 `last_report_run`(`at`, `report`, `result`)을 이번 실행으로 바꾼다.

→ 완료: 범위 점검은 별도 리포트가 있고, 범위 없는 전체와 대화형 주기는 `last_run.report`와 `last_report_run.report`가 이번 리포트를 가리킨다. 헤드리스 주기는 프롬프트가 정한 경로에 리포트를 썼다.

## PR 대조

헤드리스 주기는 PR 대조를 하지 않는다. `inputs.txt` 첫머리의 PR 대조 차례가 지난달이면 리포트 `## 제안` 절에 "PR 대조 {지난달} 차례: 대화형에서 `rules-refresh PR`" 한 항목을 낸다.

인자가 PR이거나, 대화형 주기인데 state.json의 `pr_eval.month`가 지난달보다 앞서거나 없으면 `~/.claude/skills/rules-refresh/pr-eval.md`를 Read하고 수행한다. 리뷰 기준 추가를 제안하기 전에는 `~/.claude/lib/work-style.md`의 코드 작업 절을 Read하고 API나 자동 검사로 막을 수 있는지 본다. PR 대조는 규칙 파일을 고치지 않으므로 리포트만 남기는 실행에서도 한다. 주기 실행이면 그 리포트 경로를 7절 리포트의 질문 절 끝에 적는다.
