## 1. 값 확정

- 첫 프롬프트: 공유 스킬 호출이면 `/이름`을 `$이름`으로 옮긴다. 이어갈 작업의 승인된 결정·현재 상태·다음 단계와 읽을 파일의 절대경로를 넣어, 이전 대화 없이 이어갈 수 있게 쓴다.
- 옵션: `--model`을 받으면 `--model {모델}`, `--effort`를 받으면 `-c model_reasoning_effort={레벨}`, 새 세션이 현재 워크스페이스 밖에 써야 하면 `--add-dir {그 디렉토리의 절대경로}`를 공백으로 이어 쓴다. 받지 않은 모델·effort는 Codex 설정 기본값을 쓴다.
- 디렉토리: 현재 작업 디렉토리.

→ 완료: 모드, 첫 프롬프트, 옵션, 디렉토리가 정해졌다.

## 2. 실행

모드의 명령 하나를 샌드박스 밖 실행으로 요청해(`sandbox_permissions: "require_escalated"`) 한 번 실행한다. cmux 탭 입력과 클립보드 복사는 샌드박스 밖에서만 된다. 옵션이 없으면 `'{옵션}'`을 뺀다.

```bash
# 새 탭
bash ~/.claude/skills/refresh-session/restart.sh codex-tab '{디렉토리}' '{첫 프롬프트}' '{옵션}'
# 재시작
bash ~/.claude/skills/refresh-session/restart.sh codex-restart '{디렉토리}' '{첫 프롬프트}' '{옵션}'
```

재시작이 cmux 탭에서 되면 이 명령 뒤에는 도구를 부르지 않는다.
