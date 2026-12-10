#!/usr/bin/env bash
# 계정 전환기 버전 훅(switcher-version)을 이 repo(mac-setup)에만 git 설정 훅(hook.<이름>.command)으로 건다.
# install.sh가 부르고, 혼자 돌려도 된다. 여러 번 돌려도 결과가 같다.
# 공통 git 디렉토리의 config에 두어 모든 worktree에 걸리고, 훅 경로는 메인 트리를 가리켜 worktree를 지워도 남는다.
set -eu

common=$(git -C "$(dirname "$0")" rev-parse --path-format=absolute --git-common-dir)
REPO_DIR=$(dirname "$common")
HOOK="$REPO_DIR/mac/git/switcher-version"

for event in pre-commit pre-merge-commit post-commit; do
  git -C "$REPO_DIR" config --local --replace-all "hook.switcher-version-$event.event" "$event"
  git -C "$REPO_DIR" config --local --replace-all "hook.switcher-version-$event.command" "$HOOK $event"
done
