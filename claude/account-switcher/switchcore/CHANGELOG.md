# 계정 전환기 변경 기록

[Claude 전환기](../README.md)와 [Codex 전환기](../../../codex/account-switcher/README.md)는 버전 하나를 함께 쓴다. Codex 전환기가 이 폴더(switchcore)를 함께 쓰기 때문이다. 버전의 정본은 `__init__.py`의 `VERSION`이다.

## 올리는 때와 번호

커밋마다 올리지 않는다. 바뀐 코드를 서비스에 반영할 때 한 번 올린다. 번호는 직전 버전 뒤의 변경 가운데 가장 큰 것으로 정한다.

- major: `config.json`이나 상태 파일 형식이 바뀌어 손으로 옮겨야 하거나, 있던 동작을 뺀다.
- minor: 새 화면이나 새 동작을 더한다.
- patch: 동작을 더하지 않고 버그를 고친다.

## 반영 순서

1. `__init__.py`의 `VERSION`을 올리고 「기록」 맨 위에 그 버전의 항목을 더한다. `tests/test_version.py`가 둘이 같은지 본다.
2. [테스트](README.md#테스트)를 돌리고 커밋한다.
3. 그 커밋에 태그 `account-switcher-v<버전>`을 단다.

   ```sh
   git -C "$HOME/git/mac-setup" tag account-switcher-v1.0.0
   ```

4. 두 서비스를 다시 띄운다. 이미 설치된 Claude 서비스에 `service-install`을 다시 실행하면 다시 띄우지 않고 끝난다.

   ```sh
   launchctl kickstart -k "gui/$(id -u)/local.claude-account-switcher"
   launchctl kickstart -k "gui/$(id -u)/local.codex-account-switcher"
   ```

5. 도는 버전을 확인한다. Claude는 `switcher.py status`의 `service_settings.switcher_version`, Codex는 `codex --account-status`의 `switcher version:` 줄이다. 두 서비스는 시작할 때마다 버전을 Claude 상태 폴더의 `service.log`와 Codex 상태 폴더의 `supervisor.log`에도 남긴다.

## 기록

### 1.0.0 (2026-12-10)

- 버전 관리 시작.
