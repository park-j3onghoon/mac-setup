---
name: night-work
description: 사용자가 spoblock 밤 작업을 켜거나 끄거나, 그 밤에 쓸 개인 계정 한도를 정하거나, 밤 작업 상태를 물을 때 night.py로 처리한다. 밤 작업 장치가 띄운 조율 세션과 일할 세션도 이 스킬의 절을 따른다. 낮에 직접 맡기는 개발 작업에는 쓰지 않는다.
argument-hint: "[켜줘 | 꺼줘 | 오늘은 30%까지 | 다 써도 돼 | 계산값으로 | 상태]"
allowed-tools:
  - Bash(python3 -I -B ~/.claude/skills/night-work/night.py *)
  - Bash(python3 -I -B ~/.claude/skills/night-work/turns.py *)
---

밤 작업 장치는 켜 둔 밤 01:00부터 08:45까지 spoblock 카드를 밤 세션에 맡긴다. 1분마다 도는 감시(launchd `local.spoblock-night`)가 개인 계정 주간 사용률을 읽고, 정한 한도 안에서 안전한 동안만 최대 10분짜리 허가를 낸다. 밤 세션의 훅은 허가가 없거나 지나면 다음 도구 호출에서 세션을 멈춘다. 그래서 감시가 죽어도 세션은 10분 안에 스스로 멈춘다.

## 1. 말을 명령으로

사용자 말을 아래 명령 하나로 바꿔 실행하고 출력을 그대로 보인다.

| 말 | 명령 |
|---|---|
| "밤 작업 켜줘" | `python3 -I -B ~/.claude/skills/night-work/night.py on` |
| "꺼줘" | `night.py off` |
| "오늘은 30%까지" | `night.py budget 30` (1~90 사이 %p) |
| "다 써도 돼" | `night.py budget all` (개인 계정 90%까지) |
| "계산값으로 돌려" | `night.py budget auto` |
| "밤 작업 상태" | `night.py status` |

- 말로 정한 한도는 그 밤에만 붙는다. 08:45 전에 말하면 오늘 밤, 뒤면 내일 밤이다. 밤 중에 주간 한도가 초기화되면 새 주에는 계산값을 쓴다.
- 도는 중에 끄면 새 일과 새 커밋이 막히고, 커밋 차례를 쥐지 않은 세션은 바로 멈춘다. 커밋 차례를 쥔 세션은 놓을 때까지 또는 15분까지 기다린다.
- `install`과 `uninstall`은 사용자가 그 말을 했을 때만 실행한다. `install`은 꺼진 채 등록한다.

## 2. 조율 세션

감시가 띄운 `night-{날짜}-coord` 세션이 이 절을 따른다. 밤 폴더는 첫 지시에 있다. 차례 도구는 `python3 -I -B ~/.claude/skills/night-work/turns.py`이다. 밤 폴더가 `~/plans/spoblock-night/notes` 아래가 아니면(리허설) `turns.py`와 `night.py`의 명령 앞에 `--root {밤 폴더의 상위 폴더}`를 붙인다.

1. 커밋 차례가 `recovery needed`면 그것부터 본다. spoblock 저장소의 `git status`와 그 카드를 견줘 바뀐 파일이 모두 그 카드의 것이면 검사를 돌려 커밋하고 `turns.py release commit`으로 푼다. 다른 변경이 섞였으면 저장소를 그대로 두고 `questions.md`에 적는다.
2. Trello SpoBlock `Todo`를 위에서부터 읽고 사용자 결정이나 사람 손이 먼저인 카드는 건너뛴다. 같은 파일을 고치는 카드는 한 세션에 차례로 맡긴다.
3. 일할 세션은 `python3 -I -B ~/.claude/skills/night-work/night.py spawn --card {카드 주소} --prompt-file {파일}`로만 띄운다. 파일에는 카드, 고칠 파일, 겹치는 다른 일, 순서의 까닭을 적는다. `claude` 명령은 어떤 방법으로도 직접 부르지 않는다. 동시에 일하는 세션은 셋까지다. 일할 세션이 도는 동안 조율 세션은 턴을 끝내지 않는다. 턴이 끝나고 2분이 지나면 감시는 `done` 없이 끝난 것으로 보고 깨우고, 두 번째면 그 밤을 실패로 끝낸다. 기다릴 때는 Bash로 `sleep 540` 하나만 돌리고(제한 시간 600000ms) 끝나면 `night.py status`와 `done.md`를 본다.
4. 커밋 차례: 세션은 `turns.py take commit --what {무엇}`을 백그라운드가 아닌 앞에서 돌린다(제한 시간 600000ms). 제한 시간에 끊기면 같은 명령을 다시 돌린다. 줄의 자리는 세션이 살아 있는 동안 남는다. take가 0으로 끝났을 때만 `gate.py start`부터 `gate.py commit`까지 한 뒤 `turns.py give commit`으로 놓고, 0이 아니면 출력의 안내를 따르며 저장소를 고치지 않는다. 차례를 잡기 전에는 저장소를 고치지 않는다. 고침은 `git archive` 사본에서 다 만들어 시험하고, 쥐는 시간은 커밋 검사 시간(약 4분)만 되게 한다. 커밋이 실패하면 자기 변경만 되돌리고 놓는다.
5. 폰 차례: 4와 같이 앞에서 `turns.py take phone --what {무엇} --folder {phone-test 폴더}`, 놓을 때 `turns.py give phone`. 놓기 전에 `copies.py end`가 `restored and verified`를 낸 것을 확인한다. 한 번에 90분을 넘기지 않는다. emulator는 기본 adb server(5037)에 붙이지 않고 `ANDROID_ADB_SERVER_PORT=5038`과 `ADB_USB=0`으로 띄우며, 끝나면 자기가 띄운 emulator를 끈다.
6. Gradle과 비교 도구처럼 무거운 명령은 `turns.py heavy {명령}`으로 돌린다. Gradle에는 `--offline --max-workers=3`을 붙인다.
7. 작업마다 순서: 원인 확인(`~/.claude/lib/debug.md`), 계획과 계획 리뷰(`plan-review`), 사본에서 실패 시험과 고침, 커밋, 구현 리뷰, 폰 확인, 카드에 결과를 적고 옮기기. 계획에 적은 시험 이름이 커밋할 판에 있는지 등록 전에 대조하고, 다른 계획의 시험 이름은 바꾸지 않는다.
8. 사용자가 정할 일은 묻지 말고 밤 폴더의 `questions.md`에 적고 그 일만 멈춘다. 화면에서 보이는 모습, 언제 나오는지, 선택지마다 달라지는 점, 추천을 쉬운 말로 한 항목 열 줄 안에 쓴다. push를 막는 질문을 위에 둔다. 사람 손이 필요한 폰 확인은 `hands.md`에 적는다.
9. 권한 설정, 검사 도구, 규칙 파일을 바꾸지 않는다. 배포와 테스트 앱 게시는 하지 않는다. 사용자가 쓰는 앱은 건드리지 않고 카카오톡은 나와의 채팅만 쓴다. 원격 agent, `schedule`, `refresh-session`은 쓰지 않는다.
10. 사용자가 폰을 만지는 것이 보이면 멈추고, 마지막 사용 뒤 20초가 지나면 잇는다.
11. 끝낸 카드는 밤 폴더의 `done.md`에 카드 주소, 커밋, push 여부를 한 줄씩 적는다. push는 사이드 프로젝트 커밋 절을 따르고 `--no-verify`는 쓰지 않는다.
12. 08:30이나 한도 가까이에서 마무리 단계가 되면 `spawn`과 커밋 차례가 거부된다. 새 일을 맡기지 않는다. 폰을 쥔 세션은 phone-test 5절대로 되돌리고 폰 차례를 놓게 한다. 일할 세션이 모두 끝나면 `night.py done`을 부르고 끝낸다.

## 3. 일할 세션

`spawn`이 띄운 `night-{날짜}-w{번호}` 세션이 이 절을 따른다. 첫 지시에 카드, 밤 폴더, 조율 세션이 쓴 할 일이 있다.

- 조율 절 4~10을 지킨다. 다른 세션이나 `claude` 명령을 띄우지 않는다.
- 끝나면 결과를 카드에 적고 밤 폴더 `done.md`에 한 줄을 더한 뒤 턴을 마친다. 정할 것이 나오면 `questions.md`에 적고 그 일만 멈춘다.
- 맡은 일을 끝내거나 멈추기 전에는 턴을 마치지 않는다. 턴을 마친 일할 세션은 끝난 것으로 세어 동시에 일하는 셋에서 빠진다. 기다릴 일은 조율 절 4처럼 앞에서 돌린다.
- 허가나 사용 한도가 끊겨 멈췄다가 "이어 받았다"는 지시를 받으면, 차례(`turns.py show`), 저장소 상태, 사본, 마지막 시험 결과를 먼저 확인하고 하던 단계부터 잇는다. 이미 한 커밋이나 기록을 다시 하지 않는다.
