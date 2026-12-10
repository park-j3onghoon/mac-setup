# 계정 전환기 변경 기록

[Claude 전환기](../README.md)와 [Codex 전환기](../../../codex/account-switcher/README.md)는 버전 하나를 함께 쓴다. Codex 전환기가 이 폴더(switchcore)를 함께 쓰기 때문이다. 버전의 정본은 `version.py`의 `SWITCHER_VERSION`이다.

## 올리는 때와 번호

서비스가 실행하는 코드, 곧 두 전환기 폴더에서 테스트가 아닌 `.py`, `.sh`, `.rb` 파일을 바꾸는 커밋마다 올린다. Codex 전환기의 `switchcore`는 심링크가 가리키는 이 폴더의 파일로 센다. README, CHANGELOG나 테스트만 바꾸는 커밋은 올리지 않는다. 번호는 그 커밋의 변경 가운데 가장 큰 것으로 정한다.

- major: `config.json`이나 상태 파일 형식이 바뀌어 손으로 옮겨야 하거나, 있던 동작을 뺀다.
- minor: 새 화면이나 새 동작을 더한다.
- patch: 동작을 더하지 않고 버그를 고친다.

`install.sh`가 이 repo에만 거는 git 훅 [`mac/git/switcher-version`](../../../mac/git/switcher-version)이 이 규칙을 지킨다. pre-commit은 실행 코드를 바꾸면서 버전을 HEAD보다 올리지 않았거나 「기록」 맨 위 항목이 새 버전이 아닌 커밋을 막는다. post-commit은 버전을 바꾼 커밋에 태그 `account-switcher-v<버전>`을 단다. 같은 이름의 태그가 이미 있으면 옮기지 않고 경고한다.

## 반영 순서

1. 실행 코드를 바꾸는 커밋에서 `version.py`의 `SWITCHER_VERSION`을 올리고 「기록」 맨 위에 그 버전의 항목을 더한다. `tests/test_version.py`가 둘이 같은지 본다.
2. [테스트](README.md#테스트)를 돌리고 커밋한다. 훅이 그 커밋에 태그를 단다.
3. 그 커밋을 `~/git/mac-setup`의 main에 합친다. 두 서비스는 이 체크아웃의 파일을 직접 실행한다.
4. 두 서비스를 [설정을 바꾼 뒤](README.md#설정을-바꾼-뒤)의 `launchctl kickstart -k` 두 줄로 다시 띄운다. 이미 설치된 Claude 서비스는 `service-install`을 다시 실행해도 다시 뜨지 않는다.
5. 도는 버전을 각 전환기 README가 적은 상태 명령으로 확인한다.

## 기록

### 1.0.0 (2026-12-10)

- 버전 관리 시작.
