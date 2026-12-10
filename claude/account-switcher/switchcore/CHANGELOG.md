# 계정 전환기 변경 기록

[Claude 전환기](../README.md)와 [Codex 전환기](../../../codex/account-switcher/README.md)는 버전 하나를 함께 쓴다. Codex 전환기가 이 폴더(switchcore)를 함께 쓰기 때문이다. 버전의 정본은 `version.py`의 `SWITCHER_VERSION`이다.

## 올리는 때와 번호

서비스가 실행하는 코드, 곧 두 전환기 폴더에서 테스트가 아닌 `.py`, `.sh`, `.rb` 파일을 바꾸는 커밋마다 올린다. Codex 전환기의 `switchcore`는 심링크가 가리키는 이 폴더의 파일로 센다. README, CHANGELOG나 테스트만 바꾸는 커밋은 올리지 않는다. 번호는 그 커밋의 변경 가운데 가장 큰 것으로 정한다.

- major: `config.json`이나 상태 파일 형식이 바뀌어 손으로 옮겨야 하거나, 있던 동작을 뺀다.
- minor: 새 화면이나 새 동작을 더한다.
- patch: 동작을 더하지 않고 버그를 고친다.

`install.sh`가 이 repo에만 거는 git 훅 [`mac/git/switcher-version`](../../../mac/git/switcher-version)이 `git commit`과 `git merge`에서 이 규칙을 어긴 커밋을 막는다. merge 커밋은 실행 코드가 다른 부모마다 그 부모의 버전보다 높아야 한다. `git revert`, `git cherry-pick`이나 `--no-verify`로 만든 커밋은 막지 못하고 경고만 하니, 새 커밋에서 올린다. 버전을 올린 커밋은 `git log -S"SWITCHER_VERSION = '<버전>'"`로 찾는다.

## 반영 순서

1. 실행 코드를 바꾸는 커밋에서 `version.py`의 `SWITCHER_VERSION`을 올리고 「기록」 맨 위에 그 버전의 항목을 더한다. `tests/test_version.py`가 둘이 같은지 본다.
2. [테스트](README.md#테스트)를 돌리고 커밋한다.
3. 그 커밋을 `~/git/mac-setup`의 main에 합친다. 두 서비스는 이 체크아웃의 파일을 직접 실행한다.
4. 두 서비스를 [설정을 바꾼 뒤](README.md#설정을-바꾼-뒤)의 `launchctl kickstart -k` 두 줄로 다시 띄운다. 이미 설치된 Claude 서비스는 `service-install`을 다시 실행해도 다시 뜨지 않는다.
5. 도는 버전을 각 전환기 README가 적은 상태 명령으로 확인한다.

## 기록

### 1.3.5 (2026-12-10)

- Claude 전환기: 도우미가 Enter를 누른 창이 그 뒤에도 같은 초점으로 보이면(Claude Code가 늦게 그림) 화면이 한 번 바뀌기 전까지 Enter를 다시 누르지 않는다. 1.3.0~1.3.4는 3초 넘게 늦게 그려지면 다음 확인에서 Enter를 또 눌러, 창이 닫힌 뒤 입력창의 초안을 보내거나 확인 창의 「Go Back」을 고를 수 있었다.

### 1.3.4 (2026-12-10)

- Claude 전환기: 끊긴 턴의 이어하기 도우미와 재시작 뒤 미룬 이어하기를 기다리는 도우미는 한도 선택창을 고르지 않고 사용자에게 둔다. 1.3.0~1.3.3은 두 기다림에서도 「Stop and wait for limit to reset」을 골라, 계정을 바꾸지 않은 채 창을 닫았다.

### 1.3.3 (2026-12-10)

- Claude 전환기: 도우미가 초점을 옮기는 사이 창이 다시 그려져 고를 선택지의 자리가 바뀌거나 사라지면 Enter를 누르지 않는다. 1.3.0~1.3.2는 초점이 한 칸 옮겨진 것만 보고, 한도 선택창이 다시 그려진 뒤 「Switch to usage credits」가 그 자리에 오면 거기서 Enter를 누를 수 있었다.
- Claude 전환기: 좁은 창이 「Stop and wait for limit to reset」을 접어 그려도 첫 단어들로 찾는다.

### 1.3.2 (2026-12-10)

- Claude 전환기: 1.2.2의 창 판정을 1.3.x가 고르는 세 창(계정 창, 그 뒤 확인 창, 한도 선택창)에 모두 쓴다. 창 제목 아래의 초점 줄이 하나이고 그 줄이 그 창의 선택지일 때만 그 창으로 읽고, 선택지는 창마다 정한 첫 글자로 찾아 몇 번째 선택지인지로 센다. 1.3.0~1.3.1은 세션 출력에 찍힌 창의 글자 아래에서 다른 창이 기다리면 그 다른 창에 키를 넣을 수 있었고, 좁은 창이 접은 선택지를 줄 수로 세었다.

### 1.3.1 (2026-12-10)

- Claude 전환기: 동작을 바꾸지 않고 1.3.0의 창 고르기 코드를 정리한다. 기다림마다 고를 창의 목록을 넘기고 같은 화면 읽기를 한 번 정의한다.

### 1.3.0 (2026-12-10)

- Claude 전환기: 재시작과 이어하기 도우미가 한도 선택창(「What do you want to do?」)에서 「Stop and wait for limit to reset」만 골라 닫고 재시작과 이어하기를 이어 간다. 사용 크레딧, 업그레이드, 「Wait here, then continue automatically」는 고르지 않고, 그 선택지가 없으면 `restart_refused:limit_options`나 `resume_skipped:limit_options`를 남긴다. 전환을 기다리는 동안에는 창을 사용자에게 둔다. 다시 뜬 세션을 가린 한도 선택창을 사용자에게 두던 동작은 이것으로 바뀐다.
- Claude 전환기: 계정 창에서 「Continue, and don't ask again」을 고른 뒤 뜨는 확인 창에서 「Continue」를 고른다.
- 공용: 터미널에 이름 붙은 키 하나를 누르는 `press_key`를 더하고, 도우미는 창의 초점을 화살표 escape 문자열 대신 cmux `send-key`의 `down`과 `up`으로 옮긴다.

### 1.2.2 (2026-12-10)

- Claude 전환기: 계정을 묻는 창은 창 제목 아래의 초점 줄이 하나이고 그 줄이 이 창의 선택지일 때만 이 창으로 읽는다. 1.1.0~1.2.1은 세션 출력에 찍힌 이 창의 글자 아래에서 다른 창이 기다리면 그 다른 창에 화살표나 Enter를 넣었다.
- Claude 전환기: 좁은 창이 「Continue, and don't ask again」을 「for」 뒤에서 접으면 그 선택지가 없다고 보고 사용자에게 두던 것과, 접힌 줄 수가 바뀌면 다른 선택지에서 Enter를 누를 수 있던 것을 고친다. 선택지는 첫 줄로 찾고 몇 번째 선택지인지로 센다.

### 1.2.1 (2026-12-10)

- Claude 전환기: 실패한 교체를 되돌릴 때는 계정 이동을 기록하지 않는다. 1.2.0은 이때 시작 계정과 로그인 계정이 같은 쓸모없는 기록을 남겼다.

### 1.2.0 (2026-12-10)

- Claude 전환기: 두 계정 사이에서 로그인을 바꿀 때(교체, 교체 되돌리기, 중단된 교체 복구) `~/.claude.json`의 `approvedAccountMoves`에 두 계정 사이 양쪽 이동을 함께 기록한다. 다른 계정으로 시작한 세션도 처음부터 묻는 창 없이 바뀐 계정으로 이어 간다. 창에서 「Continue, and don't ask again」을 고르는 동작은 기록이 통하지 않을 때를 위해 그대로 둔다.

### 1.1.1 (2026-12-10)

- Claude 전환기: 계정을 묻는 창의 선택은 재시작과 이어하기 도우미만 한다. 감시(watcher)는 키를 넣지 않고 그 창이 뜬 세션의 도우미를 깨우며, 관리 실행기(managed_session)의 준비 확인은 창을 건드리지 않는다.

### 1.1.0 (2026-12-10)

- Claude 전환기: 세션을 시작한 계정과 저장된 로그인이 달라 Claude Code가 보내지 않은 턴(`stored_login_refused`)을 이어서 하게 하고, 어느 계정으로 이어 갈지 묻는 창에서 「Continue, and don't ask again」만 고른다. 그 선택지가 없으면 아무것도 고르지 않고 `resume_skipped:session_owner`나 `restart_refused:session_owner`를 남긴다.

### 1.0.0 (2026-12-10)

- 버전 관리 시작.
