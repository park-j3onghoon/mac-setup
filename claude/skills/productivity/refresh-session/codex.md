## 1. 값 확정

- 첫 프롬프트: 공유 스킬 호출이면 `/이름`을 `$이름`으로 옮긴다. 이어갈 작업의 승인된 결정·현재 상태·다음 단계와 읽을 파일의 절대경로를 넣어, 이전 대화 없이 이어갈 수 있게 쓴다.
- 디렉토리: 현재 작업 디렉토리.

→ 완료: 모드, 첫 프롬프트, 디렉토리가 정해졌다.

## 2. 실행

모드의 명령 하나를 샌드박스 밖 실행으로 요청해(`sandbox_permissions: "require_escalated"`) 한 번 실행한다. cmux 탭 입력과 클립보드 복사는 샌드박스 밖에서만 된다.

```bash
# 새 탭
bash ~/.claude/skills/refresh-session/restart.sh codex-tab '{디렉토리}' '{첫 프롬프트}'
# 재시작
bash ~/.claude/skills/refresh-session/restart.sh codex-restart '{디렉토리}' '{첫 프롬프트}'
```

재시작이 cmux 탭에서 되면 이 명령 뒤에는 도구를 부르지 않는다.
