# mac-setup

새 맥 초기 셋업용 설정 모음. 레포를 clone하고 `install.sh`를 실행하면 zsh·Homebrew·Claude Code·Codex CLI 설정이 한 번에 구성된다.

## 레포 내용물

```
mac-setup/
├── install.sh            # 자동 셋업 스크립트 (symlink 기반)
├── claude/               # ~/.claude/ 로 symlink 대상
│   ├── CLAUDE.md
│   ├── settings.json     # MCP 권한, hook, 플러그인 목록
│   ├── statusline-command.sh
│   ├── set-tab-title.sh  # 터미널 탭 제목과 세션 이름 설정
│   ├── hooks/            # PreToolUse 훅 (되돌릴 수 없는 git 명령 차단) · SessionStart 훅 (/refresh-session 다음 명령 입력)
│   ├── skills/           # engineering/ · productivity/ 버킷 (스킬 목록은 아래 표)
│   ├── lib/              # 스킬이 포인터로 읽는 하위 공용 모듈 (코드 규칙, API 설계, 리뷰 기준·절차, 다른 AI 교차 검증)
│   └── account-switcher/ # 사용률에 따라 Claude Code 로그인 계정을 자동 전환 (설정은 claude/account-switcher/README.md)
├── scripts/              # 설정 검사와 시험을 한 번에 실행 (check) · 설정 검사 (check-layers · verify · check-text · check-pair · check-loaded-size) · 스킬 연결 (sync-codex-skills)
├── private/              # 회사 전용 설정 (gitignore, 클론에 포함되지 않음)
├── codex/                # ~/.codex/ 로 symlink 대상
│   ├── AGENTS.md
│   ├── config.toml       # symlink 대신 없을 때만 복사
│   ├── hooks.json
│   ├── hooks/            # Claude의 deny 규칙을 Codex에 적용하는 훅
│   ├── chrome-devtools/  # Codex chrome-devtools MCP 공유 연결 브리지 (config.toml이 실행)
│   ├── account-switcher/ # 사용률에 따라 Codex 로그인 계정을 자동 전환 (설정은 codex/account-switcher/README.md)
│   └── skills/           # .system만 추적(install.sh가 링크하지 않음). 공개·회사 스킬 전체는 같은 Claude 원본을 링크
├── vscode/               # ~/Library/Application Support/Code/User/ 로 symlink 대상
│   ├── settings.json     # PyCharm 스타일, JDK 21, Kotlin/TS/Python 포매터, 파일 중첩 등
│   ├── keybindings.json  # PyCharm 단축키 (Cmd+B 토글, Cmd+1/2/4 패널 토글, Cmd+Esc 등)
│   └── extensions/       # 로컬 확장 소스 (goto-declaration-or-usages: Cmd+B 정의 ↔ 사용처). 설치는 setup-notes.md
├── rancher/              # Rancher Desktop을 쉬는 동안 끄는 launchd 에이전트 (설치는 rancher/README.md)
├── cmux/                 # cmux 알림 필터 (등록은 cmux/README.md)
└── mac/
    ├── zshrc             # oh-my-zsh + 플러그인 + alias + PATH
    ├── zprofile          # brew shellenv
    ├── Brewfile          # brew bundle (앱 + VSCode 확장 포함)
    └── setup-notes.md    # 자동화 안 되는 수동 단계
```

## 스킬

Claude Code에서는 `/이름`, Codex에서는 `$이름`으로 실행한다. 공개·회사 스킬 전체가 같은 원본을 공유하며, 두 도구 모두 요청에 맞는 스킬을 AI가 스스로 고를 수도 있다. 회사 전용 스킬은 git이 추적하지 않는 `private/` 트리에 있어 이 목록에 없다.

### engineering

| 스킬 | 하는 일 |
|---|---|
| [`/ai-review`](claude/skills/engineering/ai-review/SKILL.md) | 다른 사람의 PR에 리뷰를 달아 달라고 할 때, PR을 위험도에 맞춘 리뷰어로 리뷰하고 코드는 고치지 않은 채 결과를 GitHub 리뷰 한 건으로 단다. 승인할 때는 함께 올릴 코멘트를 고르고, CRITICAL이 있으면 CRITICAL 코멘트만 달아 수정을 요청한다. 올리기 전에 초안을 승인받는다. 내 PR을 고치는 리뷰와 GitHub에 올리지 않는 읽기 전용 리뷰에는 쓰지 않는다. |
| [`/app-develop`](claude/skills/engineering/app-develop/SKILL.md) | 사용자가 개인 사이드 프로젝트의 기능 구현, 버그 수정, 리팩터링, 성능 개선을 맡기거나 이어 달라고 할 때 결정, 계획, 구현, 이전 버전과의 비교, 구현 리뷰, 최종 비교를 거쳐 개인 저장소 push까지 진행하고 Trello에 작업과 정책을 기록한다. 진행 중인 작업은 앞 단계의 결과를 확인해 처음 빠진 단계부터 이어간다. 테스트 앱 배포와 회사 저장소 작업에는 쓰지 않는다. |
| [`/bug-verify`](claude/skills/engineering/bug-verify/SKILL.md) | 개인 프로젝트의 버그 수정을 확인할 때 수정 전 커밋에서 같은 조건으로 버그를 재현하고 수정 커밋에서 같은 절차로 고쳐졌는지 확인한 뒤 두 버전, 절차, 결과와 판정을 Trello 작업 카드에 기록한다. 원인을 찾는 조사에는 쓰지 않는다. |
| [`/cso`](claude/skills/engineering/cso/SKILL.md) | 레포 전체 보안 감사를 해 달라고 할 때, Read-only로 시크릿·공급망·CI/CD·OWASP·STRIDE를 훑어 exploitable한 발견과 없앨 수 있는 의존성·외부 서비스를 보고서로 낸다. 브랜치 변경분만 보는 보안 점검에는 쓰지 않는다. |
| [`/diagnose`](claude/skills/engineering/diagnose/SKILL.md) | 이상 현상·오류·불일치에 대해 "분석해줘", "확인해줘"처럼 문제 여부와 대응 판단을 요청받았을 때, 근거를 조사해 상황·원인·문제 판단·영향·복구·근본 해결·검증을 정리한다. 단순 현황 조회, 일반 데이터 분석, 수정 실행만 요청한 경우에는 쓰지 않는다. |
| [`/front`](claude/skills/engineering/front/SKILL.md) | 개발 작업을 결정부터 PR의 AI 리뷰 대응, 운영 배포와 모니터링까지 맡기거나 그 과정을 이어 달라고 할 때 쓴다. 진행 중인 작업은 앞 단계의 결과를 확인해 처음 빠진 단계부터 이어간다. 개인 사이드 프로젝트와 한 단계만 맡기는 요청에는 쓰지 않는다. |
| [`/grill`](claude/skills/engineering/grill/SKILL.md) | 계획·초안·주제의 결정을 확인해 달라고 할 때 결정을 끝까지 캐묻는다. 사실은 내가 찾고, 갈림길은 한 턴에 하나씩 묻고, 합의된 결정을 decisions.md로 남긴다. 답이 하나로 정해지는 사실 질문에는 쓰지 않는다. |
| [`guard`](claude/skills/engineering/guard/SKILL.md) | 코드·설정을 고치는 작업을 시작할 때 이번 세션에 안전 모드를 건다. 위험 명령을 경고하고, 고칠 디렉토리 밖을 편집할 때 확인한다. 읽기만 하는 조사·답변에는 쓰지 않는다. |
| [`/implement`](claude/skills/engineering/implement/SKILL.md) | 확정된 계획이나 범위를 구현하고 검증한 뒤 커밋한다. 독립적인 수정은 이번 변경을 직접 확인하고, 여러 단계로 이어지는 작업은 브랜치 전체를 정리한다. 원인을 모르는 버그 수정에는 쓰지 않는다. |
| [`/implement-review`](claude/skills/engineering/implement-review/SKILL.md) | 내 PR이나 구현 커밋을 리뷰해 달라고 할 때 위험도에 맞춘 리뷰어로 리뷰한다. 다시 리뷰할 때는 직전 리뷰 뒤 커밋만 보고, `--full`이면 처음부터 다시 본다. 발견마다 고치거나 하나씩 물어 반영하고, 테스트 통과 후 수정분을 별도 커밋한다. 다른 사람의 PR 리뷰에는 쓰지 않는다. |
| [`/investigate`](claude/skills/engineering/investigate/SKILL.md) | 버그·에러·장애의 원인을 모를 때 근본 원인까지 추적해 고치고 DEBUG REPORT로 마감한다. 원인과 고칠 곳이 이미 정해진 수정에는 쓰지 않는다. |
| [`/perf-compare`](claude/skills/engineering/perf-compare/SKILL.md) | 개인 프로젝트의 성능 개선을 확인할 때 이전 버전과 개선 버전을 같은 조건에서 10회씩 재서 worst, best, avg를 비교하고, 나빠진 값 없이 avg나 worst가 흔들림 폭보다 크게 좋아졌는지 판정해 Trello 작업 카드에 기록한다. 성능 문제의 원인 조사에는 쓰지 않는다. |
| [`/phone-test`](claude/skills/engineering/phone-test/SKILL.md) | 사용자가 개인 프로젝트의 앱을 안드로이드폰에서 테스트해 달라고 할 때 비교할 빌드를 이름 붙은 사본으로 쓰는 앱 옆에 깔고, 빌드마다 같은 검사를 돌려 결과를 나란히 작업 카드에 기록한 뒤 테스트 전에 켜져 있던 앱으로 되돌린다. 이전 버전 대비 성능 판정과 버그 재현 판정에는 쓰지 않는다. |
| [`/plan-decisions`](claude/skills/engineering/plan-decisions/SKILL.md) | 구현 계획을 세우거나 고칠 때 제품 동작, 시스템, 데이터, 출시 기준에서 사용자가 정할 선택을 찾는다. 이미 합의한 내용은 재사용하고 새 결정만 묻는다. 계획 전체의 결함을 찾는 리뷰에는 쓰지 않는다. |
| [`/plan-review`](claude/skills/engineering/plan-review/SKILL.md) | 구현 전 계획의 범위, 실패 가능성과 검증 방법을 리뷰한다. 영향이 크거나 불확실하면 관련 분야 리뷰어와 다른 AI로 교차 검증한다. 구현한 코드와 PR의 리뷰에는 쓰지 않는다. |
| [`/policy-record`](claude/skills/engineering/policy-record/SKILL.md) | 개인 프로젝트에서 개발 정책이나 도메인 정책을 정하거나 바꿨을 때 기록한다. 개발 정책은 저장소 정책 파일에만 적고 Trello에는 그 파일 링크 카드만 둔다. 도메인 정책은 Trello 정책 리스트의 상위 카드에 정해진 정책 문장을, 정책마다 하위 카드에 정한 상황, 시각, 근거와 바뀐 이력을 올린다. 정책을 정하는 질문에는 쓰지 않는다. |
| [`/pr-create`](claude/skills/engineering/pr-create/SKILL.md) | 새 PR을 Draft로 만들거나 기존 PR에 AI 리뷰를 요청할 때 쓴다. 기본으로 CodeRabbit을 포함한 AI 리뷰어 4개에 요청하고 지적에 대응한다. 기존 PR의 리뷰 답글만 요청받으면 사용자 말투로 초안을 보여 준다. PR 없이 push만 하는 요청과 다른 사람의 PR 리뷰에는 쓰지 않는다. |
| [`/push-commit`](claude/skills/engineering/push-commit/SKILL.md) | 사용자가 push를 요청할 때 변경을 커밋하고 브랜치를 push한 뒤, PR이 있으면 제목·본문을 코드에 맞춘다. 사람 리뷰를 받기 전이면 Claude가 push하고, 받은 뒤면 사용자가 push한다. push 요청이 없는 로컬 커밋에는 쓰지 않는다. |
| [`/card-priority`](claude/skills/engineering/card-priority/SKILL.md) | 개인 프로젝트 Trello 할 일 리스트에 카드를 만들거나 할 일로 되돌렸을 때 그 카드를 우선순위 자리에 끼워 넣고, 요청하면 리스트 전체를 다시 줄 세운다. 카드 글 작성과 진행 기록에는 쓰지 않는다. |
| [`/release-record`](claude/skills/engineering/release-record/SKILL.md) | 개인 프로젝트의 테스트 앱을 게시한 뒤 Trello 배포 리스트의 상위 카드를 현재 배포 버전으로 고치고, 이번 배포에서 바뀐 것을 요약한 하위 카드를 만든다. 배포 자체에는 쓰지 않는다. |
| [`/structure-review`](claude/skills/engineering/structure-review/SKILL.md) | 개인 프로젝트의 구조를 점검해 달라고 하거나 테스트 앱을 새로 게시한 뒤, 코드와 버그 이력을 읽어 정리할 곳을 최대 3곳 고른다. 사용자가 정할 구조와 데이터 문제는 지금 구조와 바꾼 구조를 그림으로 보여 하나씩 고침, 미룸, 그대로 둠을 받고, 고칠 곳은 다음 기능보다 먼저 할 카드로 남긴다. 계획이나 커밋의 리뷰, 함수 단위 정리에는 쓰지 않는다. |
| [`/test-app-deploy`](claude/skills/engineering/test-app-deploy/SKILL.md) | 개인 프로젝트의 테스트 앱 배포를 요청하면 버전과 서명을 확인해 지정한 테스트 트랙에 게시하고 Trello에 기록한다. 이미 게시한 버전의 동작 확인 요청은 재배포 없이 결과만 갱신한다. 배포 여부 조회와 회사 서비스 배포에는 쓰지 않는다. |

기본 흐름은 `/implement`(테스트·구현 커밋) → `/implement-review`(테스트·별도 수정 커밋) → `/push-commit` → `/pr-create`(Draft 생성, AI 리뷰 요청과 지적 대응)다.

개인 프로젝트는 `/app-develop`이 `/grill` → `/plan-decisions` → `/implement` → `/bug-verify` 또는 `/perf-compare` → `/implement-review` → 최종 비교 → `/push-commit`으로 잇는다. 테스트 앱 배포는 `/test-app-deploy`로 따로 요청한다.

### productivity

| 스킬 | 하는 일 |
|---|---|
| [`/explain-issue`](claude/skills/productivity/explain-issue/SKILL.md) | 문제의 경위를 설명할 때 현재 상황, 처음 문제가 생긴 이유, 실제로 취한 조치, 조치 뒤에 생기거나 남은 문제를 정리한다. 원인을 새로 조사하거나 고치는 요청에는 쓰지 않는다. |
| [`/explain-html`](claude/skills/productivity/explain-html/SKILL.md) | 개념·설계·코드 흐름을 그림이 든 HTML 해설서로 설명해 달라고 할 때, 주제를 조사해 인라인 SVG 도식이 들어간 단일 파일 HTML 해설서를 만들고 ~/plans에 저장한 뒤 브라우저로 연다. 채팅 답으로 충분한 설명에는 쓰지 않는다. |
| [`/mastery-tutor`](claude/skills/productivity/mastery-tutor/SKILL.md) | 슬랙 스레드나 개념을 배울 목적에 맞춰 나머지를 여는 핵심을 최대 3개로 좁히고, 아직 확인되지 않은 실제 판단만 한 번에 하나씩 묻는다. 틀린 답은 그 답을 만든 가정을 짚어 다시 생각하게 하고, 문제를 마칠 때마다 전문가의 판단 과정을 보인 모범 풀이와 진척을 보인다. 학습 정리·오답·진행 상황을 Codex와 Claude 공용 로컬 기록에 저장해 이전 학습을 재사용하고 중단 뒤 이어서 할 수 있다. "완전히 이해할 때까지 질문해", "퀴즈로 공부하자", "전에 하던 학습 이어서"에 쓴다. 단순 요약이나 일회성 개념 설명에는 쓰지 않는다. |
| [`/night-work`](claude/skills/productivity/night-work/SKILL.md) | 사용자가 spoblock 밤 작업을 켜거나 끄거나, 그 밤에 쓸 개인 계정 한도를 정하거나, 밤 작업 상태를 물을 때 night.py로 처리한다. 밤 작업 장치가 띄운 조율 세션과 일할 세션도 이 스킬의 절을 따른다. 낮에 직접 맡기는 개발 작업에는 쓰지 않는다. |
| [`/refresh-session`](claude/skills/productivity/refresh-session/SKILL.md) | 사용자가 새 세션에서 이어 가자고 할 때, 다음 작업을 새 프로세스의 빈 컨텍스트에서 잇는다. Claude Code·Codex 둘 다 지금 세션을 끄고 같은 cmux 탭에서 다시 띄우거나(Claude Code는 설치된 최신 버전으로) 새 탭 명령을 만든다. 지금 세션에서 이어 하는 작업에는 쓰지 않는다. |
| [`/rules-refresh`](claude/skills/productivity/rules-refresh/SKILL.md) | AI 규칙을 다시 짜거나 주기 갱신·PR 대조를 해 달라고 할 때, AI 규칙(진입 파일·lib·instructions·스킬·검사 스크립트)을 개발 방법론과 Simple Design 기준에 맞춰 다시 짜고, 매주 바뀐 것만 갱신하며, 매달 지난달 머지 PR로 리뷰 규칙을 리뷰봇·사람 리뷰와 대조한다. 정해진 문장을 고치는 요청에는 쓰지 않는다. |

### 공용 하위 모듈

스킬이 포인터로 읽는 파일이다. 직접 호출하지 않는다.

| 모듈 | 내용 |
|---|---|
| [`lib/work-style.md`](claude/lib/work-style.md) | 일하는 규칙: 도구와 기술 선택, 묻는 것과 정하는 것, 코드 작업, 요청 읽기, 알리기, 운영, 맥 도구 (`~/.claude/CLAUDE.md`가 import해 모든 작업에 적용) |
| [`lib/answer-style.md`](claude/lib/answer-style.md) | 답변·문서 작성 규칙 (`~/.claude/CLAUDE.md`가 import해 모든 답변에 적용) |
| [`lib/slack.md`](claude/lib/slack.md) | Slack 초안의 꼴, 승인 없이 보내는 요청과 그 밖의 전송 승인 절차 |
| [`lib/mac-tools.md`](claude/lib/mac-tools.md) | 맥 도구 설치 규칙(brew 먼저, 공식 문서의 명령만) · 로컬 docker가 연결되지 않을 때 켜는 법 |
| [`lib/debug.md`](claude/lib/debug.md) | 문제 원인을 찾고 고치는 순서: 증상 → 이론과 코드 → 원인 후보 → 실험 → 수정 → 판정 |
| [`lib/cleanup.md`](claude/lib/cleanup.md) | 작업이 만든 파일을 둘 곳, 쓰고 나서 지울 때와 남길 때의 기준 |
| [`lib/document-tone.md`](claude/lib/document-tone.md) | PR 본문·RFC·카드 같은 문서의 문장 끝 규칙 |
| [`lib/comment-tone.md`](claude/lib/comment-tone.md) | 내 계정으로 다는 리뷰 코멘트·리뷰 본문·답글의 말투 (직접 쓴 GitHub 코멘트에서 뽑은 문장 끝·묻는 법·nit·LGTM·감사 표현) |
| [`lib/diagram/`](claude/lib/diagram/) | 도식 형식 고르기(코드블록 · markdown 표 · HTML) · HTML 틀 둘(양의 이동을 보이는 생키 도식, 단계별 흐름과 경로를 비교하는 흐름 지도) |
| [`lib/explain/`](claude/lib/explain/) | 개념 설명 서술 방식 |
| [`lib/coding/`](claude/lib/coding/) | 코드 규칙. 분야별 모듈(process·architecture·domain·types·design·tests·errors·functions·file-layout·comments·naming·db·repositories·api·ui)이고 스택 규칙은 `{분야}-{스택}.md` 파일(python·frontend·proto)에 있다. 목차 `index.md`가 작업마다 읽을 모듈을 고른다 |
| [`lib/api-aip/`](claude/lib/api-aip/) | API 설계 규칙: 트랙(proto·REST) 선택, 적용/보류 정책, 트랙별 체크. `aip/`는 Google API Improvement Proposals(https://google.aip.dev, CC BY 4.0)를 한국어로 요약한 것 |
| [`lib/guard.md`](claude/lib/guard.md) | 위험 명령 경고·디렉토리 편집 제한 |
| [`lib/grill.md`](claude/lib/grill.md) | 기존 합의와 사실을 확인하고 남은 사용자 결정을 묻는 순서 |
| [`lib/explain-html.md`](claude/lib/explain-html.md) | HTML 해설서 작성 규칙 |
| [`lib/cross-check.md`](claude/lib/cross-check.md) | 다른 AI 교차 검증(Claude면 Codex, Codex면 Claude) 실행·회수 |
| [`lib/codex.md`](claude/lib/codex.md) | 공유 스킬의 도구·질문·서브에이전트 호출을 Codex에 맞추는 규칙 |
| [`lib/owasp.md`](claude/lib/owasp.md) | OWASP 5종 점검 항목·source→sink 증명 |
| [`lib/plans-path.md`](claude/lib/plans-path.md) | 작업 산출물 저장 경로 규칙 · HTML 파일 백업·열기 |
| [`lib/pr-rules.md`](claude/lib/pr-rules.md) | 브랜치·커밋·PR 본문·리뷰 대응·stacked PR 규칙 |
| [`lib/push.md`](claude/lib/push.md) | 대상 확정(브랜치·저장소·PR), push(사람 리뷰 여부로 push할 사람을 정함·stacked 전파), PR 제목·본문 갱신 절차 |
| [`lib/review/`](claude/lib/review/) | 코드 리뷰 기준(공통·언어별·도구별·관점·보안 게이트) · 리뷰 준비(PR 링크 → diff) · 문제 지점 찾기(리뷰 공통 절차) · 지적 반영(AUTO-FIX·ASK) · 주장 검증 |
| [`lib/skill-agents.md`](claude/lib/skill-agents.md) | 스킬에 적힌 역할의 에이전트를 부르고 결과를 이어받는 순서 |
| [`lib/skill-writing.md`](claude/lib/skill-writing.md) | 스킬·모듈 작성 규칙 25개 |
| [`lib/side-project.md`](claude/lib/side-project.md) | 개인 프로젝트 스킬이 함께 쓰는 저장소 설정 파일(`PROJECT-CONFIG.md`) 절, 커밋할 브랜치, 산출물 폴더, Trello 쓰기와 작업 카드, 상위 카드와 하위 카드 모양 |
| [`lib/gates.md`](claude/lib/gates.md) | 개인 프로젝트의 구현 전 등록, 상황 점검, 작업 분리와 구조 결정, 마감 판정 기록의 꼴 |

## 새 맥에서 사용법

```bash
# 1. clone
git clone git@github.com:park-j3onghoon/mac-setup.git ~/git/mac-setup

# 2. 셋업 스크립트 실행
cd ~/git/mac-setup
bash install.sh

# 3. 새 터미널 열거나
source ~/.zshrc

# 4. 로그인
claude login
codex login                          # 회사 계정
CODEX_ACCOUNT=personal codex login   # 개인 계정

# 5. 수동 단계는 mac/setup-notes.md 확인
```

## 설치 방식: symlink

`bash install.sh`는 멱등입니다. 레포의 `claude/*.md`·`claude/*.sh`·`settings.json`·`claude/lib/*`·`claude/hooks/*`와 버킷 안 스킬을 각각 symlink하고, 대상이 사라진 symlink는 지웁니다. 공개·회사 스킬은 Codex에도 같은 원본으로 연결합니다. 스킬을 추가하면 이름 목록을 수정할 필요 없이 다음 설치 때 반영됩니다.

전체 맥 셋업 없이 스킬 연결만 갱신할 때는 `python3 scripts/sync-codex-skills.py`를 실행합니다. `--dry-run`은 변경 예정 목록, `--check`는 동기화 상태를 확인합니다. `--project <경로>`를 붙이면 같은 이름의 프로젝트 사본을 해당 프로젝트의 `.codex/skill-backups/` 또는 `.agents/skill-backups/`로 백업하고 공용 스킬을 사용합니다. 프로젝트 전용 이름의 스킬과 Codex 시스템 스킬은 유지합니다.

Claude 앱이 자동 배포하는 `synced/` 스킬과 플러그인은 각 제품의 설치·연결 방식으로 관리합니다.

레포 파일이 `~/.claude/CLAUDE.md`, `~/.zshrc` 등으로 symlink 됩니다. 실 파일을 에디팅하면 레포가 자동으로 바뀌므로 git으로 변경 추적이 바로 됩니다. 로그·캐시(`~/.claude/sessions/`, `~/.codex/history.jsonl` 등)는 `~/.claude`·`~/.codex` 내에 실물 디렉토리로 남아 레포에는 섞이지 않습니다.

## 반영 범위

**포함**: 언어·프로젝트와 무관한 **범용 개발 환경**: 코딩 룰, 스킬(리뷰/계획/디버깅/보안), CLI 설정, zsh + Homebrew, VSCode 글로벌 설정/키바인딩/확장.

**제외**:
- 시크릿(Linear API key, Redash config, 인증 토큰)
- 회사/업무 특화 스킬(옵시디언·Linear 통합용 `linear-card` 등)
- 프로젝트별 메모리, 세션 로그, 히스토리, 캐시
- 사용자 특정 프로젝트 경로(예: `~/.codex/config.toml`의 `[projects.*]` 엔트리)

## 업데이트 흐름

설정을 바꾸면:

```bash
cd ~/git/mac-setup
git status               # symlink 경유로 수정된 변경사항이 보임
git add ... && git commit -m "설명"
git push
```

새 맥에서는 `git pull`만 하면 symlink가 자동으로 최신 설정을 가리킨다.
