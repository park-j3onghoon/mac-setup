#!/usr/bin/env bash
# PreToolUse(Bash): 되돌릴 수 없는 git 명령을 에이전트가 실행하지 못하게 막는다.
# 사용자는 프롬프트에 `! <명령>` 으로 직접 실행할 수 있다. 차단 대상은 ~/.claude/lib/guard.md 가 사용자 실행으로 정한 명령과 같다.

set -uo pipefail
CMD=$(jq -r '.tool_input.command // empty' 2>/dev/null)
[ -z "$CMD" ] && exit 0
# 줄 끝 \ 로 이어 쓴 명령은 한 줄로 합쳐 본다.
CMD=${CMD//$'\\\n'/ }

deny() {
  jq -cn --arg reason "$1" '{
    hookSpecificOutput: {
      hookEventName: "PreToolUse",
      permissionDecision: "deny",
      permissionDecisionReason: $reason
    }
  }'
  exit 0
}

# git 과 하위 명령 사이의 전역 옵션(-C <경로>, -c <키>=<값>, --git-dir=<경로>, --no-pager 등)을 건너뛴다.
ARG=$'("[^"]*"|\'[^\']*\'|[^[:space:]"\'|;&])+'
OPT='([[:space:]]+(-[Cc]|--(git-dir|work-tree|namespace|config-env|attr-source))[[:space:]]+'"$ARG"'|[[:space:]]+-'"$ARG"')'
GIT='git'"$OPT"'*[[:space:]]+'

# 에이전트의 Bash에만 적용한다. 터미널과 저장소 자체의 커밋 절차는 바꾸지 않는다.
if [[ "$CMD" == *commit* ]]; then
  # 충돌을 푼 머지를 준비된 메시지 그대로 마치는 커밋은 통과한다. 스택으로 쌓은 브랜치의 머지는 merge-commit이 받지 않는다.
  FINISH_MERGE='s/git([[:space:]]+-C[[:space:]]+'"$ARG"')?[[:space:]]+commit[[:space:]]+--no-edit[[:space:]]*($|[;|&])/\3/g'
  START="(^|[[:space:];|&(]|-[lc]*c[[:space:]]+[\"'])"
  if grep -qE "$START"'([^[:space:];|&]*/)?'"$GIT"'commit([[:space:];|&)]|$)' <<<"$(sed -E "$FINISH_MERGE" <<<"$CMD")"; then
    deny "한 목적만 커밋하세요(~/.claude/lib/pr-rules.md 작업 분리 절). gate.py start와 inspect 뒤 실행
python3 -I -B ~/.claude/skills/app-develop/gate.py commit <계획 경로>
원격 기본 브랜치 머지 충돌은 해결하고 git add한 뒤 실행
python3 -I -B ~/.claude/skills/app-develop/gate.py merge-commit"
  fi
fi
if grep -qE "$GIT"'merge([[:space:]]+[^|;&]*)?[[:space:]]--continue([[:space:];|&\"'\'')]|$)' <<<"$CMD"; then
  deny "머지 커밋은 원격 기본 브랜치를 머지할 때만 만듭니다. 충돌을 풀고 git add한 뒤 python3 -I -B ~/.claude/skills/app-develop/gate.py merge-commit을 실행하세요. 다른 브랜치의 머지는 사용자에게 확인받아 사용자가 '! <명령>' 으로 마칩니다."
fi

# push 전 검사 훅을 끄는 설정 키. -c 값은 따옴표 안에 공백이 있어도 한 덩어리로 본다.
HOOK_KEY='(core\.hookspath|hook\.|include(if)?\.)'
HOOK_OPT='[[:space:]]+(-c[[:space:]]+|--config-env[=[:space:]])("'"$HOOK_KEY"'[^"]*"|'"'$HOOK_KEY[^']*'"'|'"$HOOK_KEY"'[^[:space:]]*)'
# git 이 읽는 전역 설정을 바꾸는 환경(같은 명령에 git push 가 있을 때만 본다)
CONFIG_VAR='(GIT_CONFIG_(GLOBAL|SYSTEM|COUNT|PARAMETERS)|XDG_CONFIG_HOME|HOME|PATH)'
PUSH='push([^[:alnum:]_-]|$)'

# printf | grep -q 는 pipefail 에서 큰 명령(64KB 넘음)의 앞쪽이 맞으면 printf 가 SIGPIPE 로 끝나 거짓이 되므로 here-string 으로 넘긴다.
case $CMD in *push*)
  # force push (--force, --force-with-lease, -f 와 -fu 같은 묶음, +refspec, --mirror)
  if grep -qE "$GIT"'push([[:space:]]+[^|;&]*)?([[:space:]]--force([[:space:]]|=|$)|[[:space:]]--force-with-lease|[[:space:]]--mirror([[:space:]]|$)|[[:space:]]-[A-Za-z]*f[A-Za-z]*([[:space:]]|$)|[[:space:]]["'\'']?\+[^[:space:]|;&])' <<<"$CMD"; then
    deny "force push 는 실행하지 않습니다. 필요하면 명령과 절차를 안내할 테니 사용자가 '! <명령>' 으로 직접 실행하세요."
  fi

  # push 전 검사 훅(mac/git/prepush-checks, 전역 설정 hook.prepush-checks)과 repo 자체 훅을 건너뛰는 push:
  # --no-verify(git 이 받는 줄임 --no-veri 포함), 훅 설정을 바꾸는 -c·--config-env, 전역 설정을 바꾸는 환경 변수(env -i, -u, unset 포함),
  # 설정 훅을 돌리지 않는 Apple git(/usr/bin/git, xcrun git)
  if grep -qE "$GIT"'push([[:space:]]+[^|;&]*)?[[:space:]]["'\'']?--no-veri(f|fy)?([^[:alnum:]-]|$)' <<<"$CMD" ||
     grep -iqE 'git'"$OPT*$HOOK_OPT$OPT*"'[[:space:]]+'"$PUSH" <<<"$CMD" ||
     grep -qE '(/usr/bin/|xcrun[[:space:]]+)'"$GIT$PUSH" <<<"$CMD" ||
     { grep -qE "$GIT$PUSH" <<<"$CMD" &&
       grep -qE '(^|[^A-Za-z0-9_])('"$CONFIG_VAR"'=|env[[:space:]]+([^|;&]*[[:space:]])?(-i([[:space:]]|$)|--ignore-environment|(-u|--unset)[=[:space:]]*'"$CONFIG_VAR"'([^A-Za-z0-9_]|$))|unset[[:space:]]+([^|;&]*[[:space:]])?'"$CONFIG_VAR"'([^A-Za-z0-9_]|$))' <<<"$CMD"; }; then
    deny "push 전 검사 훅(prepush-checks)을 건너뛰는 push 는 실행하지 않습니다. 검사가 실패하면 원인을 고친 뒤 다시 push 하세요. 건너뛰어야 하면 사용자가 '! <명령>' 으로 직접 실행하세요. 이 형태가 명령 글자 어디에 있어도 막으니, 커밋 메시지나 PR 본문의 글이면 Write 도구로 파일에 쓰고 git commit -F 나 --body-file 로 넘기세요."
  fi
  ;;
esac

# push 전 검사 훅을 끄는 설정 저장(git config 의 hook.*, core.hooksPath, include 키 쓰기). --get, --list 같은 읽기는 통과한다.
case $CMD in *config*)
  if grep -iqE "$GIT"'config([[:space:]]+[^|;&]*)?[[:space:]](--unset(-all)?|--add|--replace-all|--(rename|remove)-section|set|unset|(rename|remove)-section)[[:space:]]+([^|;&]*[[:space:]])?["'\'']?'"$HOOK_KEY" <<<"$CMD" ||
     grep -iqE "$GIT"'config([[:space:]]+[^|;&]*)?[[:space:]]["'\'']?'"$HOOK_KEY"'[^[:space:]|;&]*[[:space:]]+[^[:space:]|;&]' <<<"$CMD"; then
    deny "훅 설정(hook.*, core.hooksPath, include)을 저장하는 git config 는 실행하지 않습니다. push 전 검사 훅(prepush-checks)이 꺼질 수 있습니다. 바꿔야 하면 사용자가 '! <명령>' 으로 직접 실행하세요."
  fi
  ;;
esac

# 커밋되지 않은 작업을 지우는 명령
if grep -qE "$GIT"'reset[[:space:]]+([^|;&]*[[:space:]])?--hard' <<<"$CMD"; then
  deny "git reset --hard 는 커밋 안 된 작업을 되돌릴 수 없게 지웁니다. 사용자가 '! <명령>' 으로 직접 실행하세요."
fi
if grep -qE "$GIT"'clean[[:space:]]+[^|;&]*-[a-zA-Z]*f' <<<"$CMD"; then
  deny "git clean -f 는 추적되지 않는 파일을 지웁니다. 지울 대상을 'git clean -n' 으로 먼저 보여드릴 테니, 실행은 사용자가 '! <명령>' 으로 하세요."
fi
if grep -qE "$GIT"'(checkout|restore)[[:space:]]+\.([[:space:]]|$)' <<<"$CMD"; then
  deny "git checkout . / git restore . 는 워킹트리 변경을 통째로 버립니다. 되살릴 파일을 먼저 확인하고, 실행은 사용자가 '! <명령>' 으로 하세요."
fi
if grep -qE "$GIT"'branch[[:space:]]+[^|;&]*-D([[:space:]]|$)' <<<"$CMD"; then
  deny "git branch -D 는 머지되지 않은 브랜치를 지웁니다. 사용자가 '! <명령>' 으로 직접 실행하세요."
fi

exit 0
