---
name: investigate
description: 버그·에러·장애의 원인을 모를 때 근본 원인까지 추적해 고치고 DEBUG REPORT로 마감한다. 원인과 고칠 곳이 이미 정해진 수정에는 쓰지 않는다.
argument-hint: "[증상 또는 에러 메시지]"
---

`~/.claude/lib/debug.md`를 Read하고 증상 확인부터 결과 판정까지 그 순서를 따른다.

- 증상 지점에서 데이터 흐름을 거슬러 읽고 에러, 스택 트레이스, 재현 단계를 모은다. 코드, 로그, 데이터로 확인할 수 없는 맥락만 한 번에 하나씩 묻는다. 서버 로그나 메트릭이 필요하면 `~/.claude/lib/grafana/index.md`에 따라 Loki와 Prometheus를 조회한다.
- 회귀는 `git log --oneline -20 -- <affected-files>`와 diff로 변경을 찾고 구간이 넓으면 `git bisect`를 쓴다. 같은 파일에서 버그가 반복되면 hotspot으로 기록한다.
- 원래 증상이 드러나는 최소 재현 절차나 테스트로 red를 확인한다. 필요하면 로컬 실험에 임시 로그나 assertion을 쓴다. 후보가 모두 기각되면 역추적한다. 추가 증거를 얻으려면 운영 계측을 배포해야 할 때는 확인한 사실, 기각한 후보와 필요한 계측을 DEBUG REPORT에 쓰고 BLOCKED로 마친다.

원인을 확인하면 수정 전에 고칠 파일을 센다. 테스트를 뺀 파일이 5개 이상이면 원인과 파일 목록을 DEBUG REPORT에 적고 BLOCKED로 마친 뒤 `/implement`를 권한다.

직접 수정할 때는 `~/.claude/lib/coding/index.md`와 수정, 회귀 테스트에 해당하는 모듈을 Read한다. 회귀 테스트가 원래 증상으로 실패하는지 확인한 뒤 근본 원인을 최소 범위로 고친다. 같은 테스트의 green과 원래 시나리오의 결과를 확인하고 `~/.claude/lib/pr-rules.md`의 테스트와 빌드 규칙에 따라 검증한 출력을 붙인다. 검증할 수 없으면 BLOCKED, hotspot이나 잔여 우려가 있으면 DONE_WITH_CONCERNS, 그 밖에는 DONE으로 보고한다.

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
