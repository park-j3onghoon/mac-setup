#!/usr/bin/env bash
# 새 맥 셋업 스크립트
# 실행 방법: bash install.sh
#
# 하는 일:
#   1. Homebrew 및 Brewfile 내 패키지 설치
#   2. Oh My Zsh + zsh 플러그인 설치
#   3. ~/.zshrc, ~/.zprofile symlink
#   4. ~/.claude/ 및 ~/.codex/ 설정 파일 symlink
#   5. 개인 repo에 회사 이름이 들어가지 않게 막는 git 훅, 이 repo의 계정 전환기 버전 훅
#   6. 후속 수동 단계 안내
#
# 특징: 멱등성 보장 (여러 번 실행해도 같은 결과).

set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# 색상 출력용
C_GREEN='\033[0;32m'
C_YELLOW='\033[1;33m'
C_BLUE='\033[0;34m'
C_RESET='\033[0m'
log()  { printf "${C_BLUE}[install]${C_RESET} %s\n" "$*"; }
ok()   { printf "${C_GREEN}[ok]${C_RESET} %s\n" "$*"; }
warn() { printf "${C_YELLOW}[warn]${C_RESET} %s\n" "$*"; }

# ---- 1. Homebrew ----
log "Homebrew 설치 확인"
if ! command -v brew >/dev/null 2>&1; then
  log "Homebrew가 없어서 설치합니다"
  /bin/bash -c "$(curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh)"
  eval "$(/opt/homebrew/bin/brew shellenv)"
else
  ok "Homebrew 감지됨"
fi

# Brewfile 기반 패키지 설치. 다시 돌릴 때 이미 있는 패키지는 올리지 않는다(업그레이드는 brew upgrade로 따로).
# brew bundle은 기본으로 brew upgrade를 하므로, 아래 python 블록보다 먼저 python을 올려 전환기 Keychain 보관본을
# 다시 승인하게 하고, 정리(cleanup)가 떠 있는 Codex 중계기의 옛 표준 라이브러리를 지운다.
log "Brewfile 기반 패키지 설치 (시간이 걸립니다)"
brew bundle install --no-upgrade --file="$REPO_DIR/mac/Brewfile"
ok "Brewfile 완료"

# Claude 계정 전환기 서비스·Stop 훅·zsh 관리 실행기는 python@3.14로 돈다. 다른 formula의 의존성으로만
# 남으면 brew autoremove가 지워 셋이 함께 멈추므로 직접 설치로 표시한다. 이미 있으면 업그레이드하지 않는다:
# 새 버전은 실행 파일 서명이 달라져 전환기 Keychain 보관본을 다시 승인해야 한다.
if brew list --versions python@3.14 >/dev/null 2>&1; then
  if brew tab --installed-on-request python@3.14 >/dev/null; then
    ok "python@3.14: 직접 설치로 표시"
  else
    warn "python@3.14를 직접 설치로 표시하지 못했습니다: brew tab --installed-on-request python@3.14"
  fi
else
  brew install python@3.14
fi

# ---- 2. Oh My Zsh + zsh 플러그인 ----
log "Oh My Zsh 설치 확인"
if [ ! -d "$HOME/.oh-my-zsh" ]; then
  RUNZSH=no KEEP_ZSHRC=yes \
    sh -c "$(curl -fsSL https://raw.githubusercontent.com/ohmyzsh/ohmyzsh/master/tools/install.sh)"
else
  ok "Oh My Zsh 감지됨"
fi

# zsh 플러그인은 Brewfile로 설치된다고 가정 (zsh-autosuggestions, zsh-syntax-highlighting).
# 없으면 brew로 설치
for pkg in zsh-autosuggestions zsh-syntax-highlighting zsh-completions; do
  if ! brew list --formula 2>/dev/null | grep -qx "$pkg"; then
    log "누락된 zsh 플러그인 설치: $pkg"
    brew install "$pkg"
  fi
done
ok "zsh 플러그인 준비"

# ---- 3. Shell dotfile symlink ----
# 회사 값이 든 실사용본은 private/ 에, 공개 레포에는 제거본을 둔다.
pick_settings() {
  if [ -f "$REPO_DIR/private/$1" ]; then echo "$REPO_DIR/private/$1"; else echo "$REPO_DIR/$1"; fi
}

link_file() {
  local src="$1"
  local dst="$2"
  if [ -L "$dst" ] && [ "$(readlink "$dst")" = "$src" ]; then
    return 0
  fi
  if [ -e "$dst" ] && [ ! -L "$dst" ]; then
    warn "$dst 가 이미 실제 파일로 존재합니다. $dst.backup 으로 이동"
    mv "$dst" "$dst.backup"
  fi
  ln -sfn "$src" "$dst"
  ok "symlink: $dst -> $src"
}

# 대상이 사라진 심링크 제거 (레포에서 파일을 지우거나 롤백했을 때 자동 정리)
prune_dangling() {
  local dir
  for dir in "$@"; do
    [ -d "$dir" ] || continue
    find "$dir" -maxdepth 1 -type l ! -exec test -e {} \; -print 2>/dev/null | while read -r l; do
      rm -f "$l"
      warn "dangling 제거: $l"
    done
  done
}

log "Shell dotfile symlink"
link_file "$REPO_DIR/mac/zshrc"    "$HOME/.zshrc"
link_file "$REPO_DIR/mac/zprofile" "$HOME/.zprofile"
link_file "$REPO_DIR/mac/ai-cli-update.zsh" "${ZSH_CUSTOM:-$HOME/.oh-my-zsh/custom}/ai-cli-update.zsh"
link_file "$REPO_DIR/mac/agent-shell.zsh" "${ZSH_CUSTOM:-$HOME/.oh-my-zsh/custom}/agent-shell.zsh"

# ---- 4. Claude 설정 ----
log "~/.claude/ 설정 symlink"
mkdir -p "$HOME/.claude/skills" "$HOME/.claude/lib"

# 규칙 문서·설정·스크립트: 레포에 있는 것을 전부 링크 (파일 추가 시 install.sh 수정 불필요)
link_file "$(pick_settings claude/settings.json)" "$HOME/.claude/settings.json"
if [ -x /opt/homebrew/opt/python@3.14/bin/python3.14 ]; then
  /opt/homebrew/opt/python@3.14/bin/python3.14 "$REPO_DIR/claude/account-switcher/plugin_recovery.py" --install-keybinding ||
    warn "Claude plugin 자동 복구 키를 등록하지 못했습니다. 기존 keybindings.json을 확인하세요."
fi

for f in "$REPO_DIR"/claude/*.md "$REPO_DIR"/claude/*.sh; do
  [ -e "$f" ] || continue
  link_file "$f" "$HOME/.claude/$(basename "$f")"
done

# 스킬은 레포에서 버킷(engineering/ productivity/)으로 정리하고, 하네스가 찾는
# ~/.claude/skills 에는 평평하게 링크한다(하네스는 한 단계만 탐색한다).
for bucket in "$REPO_DIR/claude/skills"/*/; do
  for skill_dir in "$bucket"*/; do
    [ -d "$skill_dir" ] || continue
    skill_name="$(basename "$skill_dir")"
    link_file "${skill_dir%/}" "$HOME/.claude/skills/$skill_name"
  done
done

# 하위 공용 모듈 (스킬이 포인터로 읽는 파일들)
for lib_entry in "$REPO_DIR/claude/lib"/*; do
  [ -e "$lib_entry" ] || continue
  link_file "$lib_entry" "$HOME/.claude/lib/$(basename "$lib_entry")"
done

mkdir -p "$HOME/.claude/hooks"
for hook in "$REPO_DIR/claude/hooks"/*; do
  [ -e "$hook" ] || continue
  link_file "$hook" "$HOME/.claude/hooks/$(basename "$hook")"
done

prune_dangling "$HOME/.claude" "$HOME/.claude/skills" "$HOME/.claude/lib" "$HOME/.claude/hooks"

# ---- 4b. 회사 전용 설정 (git 미추적, 있을 때만) ----
# 전부 유저 레벨(~/.claude)로만 배포한다. 프로젝트 레벨 .claude 는 쓰지 않는다.
if [ -d "$REPO_DIR/private" ]; then
  log "회사 전용 설정 symlink"
  for f in "$REPO_DIR"/private/claude/*.md; do
    [ -e "$f" ] || continue
    link_file "$f" "$HOME/.claude/$(basename "$f")"
  done
  for skill_dir in "$REPO_DIR/private/claude/skills"/*/; do
    [ -d "$skill_dir" ] || continue
    link_file "${skill_dir%/}" "$HOME/.claude/skills/$(basename "${skill_dir%/}")"
  done
  for lib_entry in "$REPO_DIR/private/claude/lib"/*; do
    [ -e "$lib_entry" ] || continue
    link_file "$lib_entry" "$HOME/.claude/lib/$(basename "$lib_entry")"
  done
  for hook in "$REPO_DIR/private/claude/hooks"/*; do
    [ -e "$hook" ] || continue
    link_file "$hook" "$HOME/.claude/hooks/$(basename "$hook")"
  done
  link_file "$REPO_DIR/private/claude/instructions" "$HOME/.claude/instructions"
else
  warn "private/ 없음: 회사 전용 설정은 건너뜁니다 (새 맥이면 별도로 복사해야 합니다)"
fi

# ---- 5. Codex 설정 ----
log "~/.codex/ 설정 symlink"
mkdir -p "$HOME/.codex/skills" "$HOME/.codex/rules" "$HOME/.local/bin"
link_file "$REPO_DIR/cmux/session.py" "$HOME/.local/bin/cmux-session"

# codex는 회사 우선 계정 자동 전환 실행기로 연다. 실제 CLI는 /opt/homebrew/bin/codex다.
link_file "$REPO_DIR/codex/account-switcher/launcher.py" "$HOME/.local/bin/codex"

for f in AGENTS.md hooks.json; do
  link_file "$REPO_DIR/codex/$f" "$HOME/.codex/$f"
done

# config.toml은 Codex가 고쳐 쓰면서 심링크를 일반 파일로 바꾸고 회사 값도 쌓이므로, 없을 때만 공개 사본을 복사한다.
if [ ! -e "$HOME/.codex/config.toml" ]; then
  cp "$REPO_DIR/codex/config.toml" "$HOME/.codex/config.toml"
  ok "copy: $HOME/.codex/config.toml"
fi

# 자동 전환 실행기는 회사 홈의 config.toml로 공유 서버를 연다(없으면 "Company configuration is missing"으로 멈춘다).
# codex login은 auth.json만 쓰므로 없을 때만 공개 사본을 시작점으로 복사한다. 회사 홈은 전환기 설정에서 읽는다.
if company_home="$(python3 -c 'import sys; sys.path.insert(0, sys.argv[1]); import profiles; print(profiles.load_settings().homes["company"])' "$REPO_DIR/codex/account-switcher")"; then
  if [ ! -e "$company_home/config.toml" ]; then
    mkdir -p -m 700 "$company_home"
    cp "$REPO_DIR/codex/config.toml" "$company_home/config.toml"
    ok "copy: $company_home/config.toml"
  fi
else
  warn "회사 Codex 홈을 읽지 못해 config.toml을 만들지 않았습니다: private/codex/account-switcher/config.json을 확인하세요"
fi

# Codex는 규칙 폴더의 심링크를 읽지 않으므로(0.168·0.169 collect_policy_files) 적용할 규칙은 복사한다.
cp "$REPO_DIR/codex/force-push.rules" "$HOME/.codex/rules/force-push.rules"
ok "copy: $HOME/.codex/rules/force-push.rules"

# Codex가 승인 때 덧붙이는 규칙은 사내 경로가 쌓이므로 private/ 에 모은다(링크라서 Codex는 읽지 않는다).
if [ -f "$REPO_DIR/private/codex/rules/default.rules" ]; then
  link_file "$REPO_DIR/private/codex/rules/default.rules" "$HOME/.codex/rules/default.rules"
fi

# 공개·회사 스킬 전체를 같은 원본으로 연결하고 Codex 호출 정책도 맞춘다.
python3 "$REPO_DIR/scripts/sync-codex-skills.py"

prune_dangling "$HOME/.codex" "$HOME/.codex/skills"

# ---- 6. VSCode 설정 ----
log "VSCode 설정 symlink"
VSCODE_USER_DIR="$HOME/Library/Application Support/Code/User"
if [ -d "/Applications/Visual Studio Code.app" ] || command -v code >/dev/null 2>&1; then
  mkdir -p "$VSCODE_USER_DIR"
  link_file "$(pick_settings vscode/settings.json)" "$VSCODE_USER_DIR/settings.json"
  link_file "$REPO_DIR/vscode/keybindings.json" "$VSCODE_USER_DIR/keybindings.json"
  ok "VSCode settings.json / keybindings.json symlink 완료"
  ok "확장은 Brewfile의 'vscode \"...\"' 라인으로 자동 설치됨"
else
  warn "VSCode가 아직 설치되지 않았습니다. Brewfile 설치 후 다시 실행하세요"
fi

# ---- 7. 개인 repo 회사 이름 차단 ----
# 개인 repo(이 repo와 같은 GitHub 계정, ~/git 아래)에만 커밋·push 검사 훅을 건다. 이름 목록은 private/git/company-terms.
log "개인 repo 회사 이름 차단 훅"
bash "$REPO_DIR/mac/git/install-company-guard.sh" && ok "company-guard: ~/.config/git/personal.gitconfig"

# 이 repo에만 계정 전환기 버전 훅을 건다. 규칙은 claude/account-switcher/switchcore/CHANGELOG.md.
bash "$REPO_DIR/mac/git/install-switcher-version.sh" && ok "switcher-version: 이 repo의 .git/config"

# 모든 repo의 push 전에 그 repo CI의 린트와 테스트를 돌린다. repo별 명령은 private/git/prepush-checks/<repo 이름>.
bash "$REPO_DIR/mac/git/install-prepush-checks.sh" && ok "prepush-checks: ~/.gitconfig"

# ---- 8. 마무리 안내 ----
cat <<'EOF'

========================================================
완료. 남은 수동 단계는 mac/setup-notes.md 를 확인하세요.

요약:
  - 새 터미널 열기 또는 `source ~/.zshrc` 실행
  - Claude Code / Codex CLI 로그인 (Codex는 회사와 개인을 따로)
      claude login
      codex login
      CODEX_ACCOUNT=personal codex login
  - 기본 설치 외 앱 (mac/setup-notes.md 참고):
      Scroll Reverser, Maccy, Karabiner-Elements,
      Rectangle, Obsidian, KakaoTalk
  - macOS 키보드 단축키 조정 (Command+Esc 등)
========================================================
EOF
