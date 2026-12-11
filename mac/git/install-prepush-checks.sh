#!/usr/bin/env bash
# push 전 검사 훅(prepush-checks)을 전역 git 설정 훅(hook.<이름>.command)으로 모든 repo에 건다. install.sh가 부르고,
# 혼자 돌려도 된다. 여러 번 돌려도 결과가 같다.
# 훅 경로는 메인 트리를 가리켜 worktree를 지워도 남는다. 설정 훅은 repo 자체 훅(.git/hooks, core.hooksPath)과 함께 돈다.
set -eu

common=$(git -C "$(dirname "$0")" rev-parse --path-format=absolute --git-common-dir)
REPO_DIR=$(dirname "$common")
HOOK="$REPO_DIR/mac/git/prepush-checks"
if [ ! -x "$HOOK" ]; then
  echo "[error] 훅 파일이 없다: ${HOOK}. 이 파일이 든 커밋을 ${REPO_DIR}의 main에 합친 뒤 다시 실행한다(없는 훅을 걸면 모든 repo의 push가 막힌다)" >&2
  exit 1
fi

git config --global --replace-all hook.prepush-checks.event pre-push
git config --global --replace-all hook.prepush-checks.command "$HOOK pre-push"
