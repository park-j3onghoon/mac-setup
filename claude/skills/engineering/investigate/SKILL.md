---
name: investigate
description: 버그·에러·장애의 원인을 모를 때 근본 원인까지 추적해 고치고 DEBUG REPORT로 마감한다. 원인과 고칠 곳이 이미 정해진 수정에는 쓰지 않는다.
argument-hint: "[증상 또는 에러 메시지]"
---

`~/.claude/lib/debug.md`를 Read하고 증상 확인부터 결과 판정까지 그 순서를 따른다.

- 증상 지점에서 데이터 흐름을 거슬러 읽고 에러, 스택 트레이스, 재현 단계를 모은다. 코드, 로그, 데이터로 확인할 수 없는 맥락만 한 번에 하나씩 묻는다. 서버 로그나 메트릭이 필요하면 `~/.claude/lib/grafana/index.md`를 Read하고 Loki와 Prometheus를 조회한다.
- 회귀는 `git log --oneline -20 -- <affected-files>`와 diff로 도입 커밋을 찾는다. 정상 커밋과 증상이 발생한 커밋 사이에 후보가 여럿 남고 같은 재현 절차로 구분할 수 있으면 `git bisect`를 쓴다. 같은 파일에서 과거 버그 수정 이력이 확인되면 해당 커밋과 함께 hotspot으로 기록한다.
- 최소 재현 절차나 테스트로 원래 증상을 확인한다. 원인 후보에 따라 중간 값이 달라지는데 기존 출력으로 구분되지 않으면 그 값에 임시 로그나 assertion을 두고 로컬에서 같은 절차를 실행한다. 후보가 모두 기각되면 기대값과 실제 값이 갈리는 지점에서 입력을 만든 호출부로 거슬러 올라가 후보를 다시 세운다. 추가 증거를 얻으려면 운영 계측을 배포해야 할 때는 확인한 사실, 기각한 후보와 필요한 계측을 DEBUG REPORT에 쓰고 BLOCKED로 마친다.

원인을 확인했고 요청받은 수정에 여러 단계의 구현 계획이 필요하면 원인, 재현 절차와 사용자가 맡긴 범위를 `implement`에 넘긴다. 구현과 검증 결과를 돌려받아 아래 DEBUG REPORT로 마친다. 직접 고칠 때는 `~/.claude/lib/coding/index.md`와 해당 모듈을 Read하고 `~/.claude/lib/coding/tests.md`의 Red / green / refactor에 따라 수정한다.

수정 뒤 원래 시나리오를 확인하고 `~/.claude/lib/pr-rules.md`를 Read하고 커밋 전 검증 결과를 DEBUG REPORT에 붙인다. 검증할 수 없으면 BLOCKED, hotspot이나 잔여 우려가 있으면 DONE_WITH_CONCERNS, 그 밖에는 DONE으로 보고한다.

```
DEBUG REPORT
════════════════════════════════════════
증상:          [사용자가 관찰한 것]
근본 원인:     [실제로 잘못된 것]
수정:          [무엇을 변경했는지, file:line]
증거:          [테스트 출력, 재현 결과]
회귀 테스트:   [file:line]
관련:          [같은 영역의 과거 버그, 아키텍처 노트]
상태:          DONE | DONE_WITH_CONCERNS | BLOCKED
════════════════════════════════════════
```

원인 구조가 복잡해 그림이 있어야 전달되면 `~/.claude/lib/explain-html.md`를 Read해 같은 내용을 HTML 해설서로 낸다.
