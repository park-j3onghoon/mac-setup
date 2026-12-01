# 수동 셋업 노트

`install.sh`로 자동화되지 않는 부분을 모아둔 체크리스트.

## 1. Claude / Codex 로그인

새 터미널에서 실행한다. `codex`는 `~/.local/bin/codex`(계정 자동 전환 실행기)로 열리고, 로그인은
회사와 개인 계정을 각각 한다.

```bash
claude login
codex login                          # 회사 계정
CODEX_ACCOUNT=personal codex login   # 개인 계정
```

`codex login`은 로그인(auth.json)만 저장한다. 자동 세션의 공유 서버는 회사 홈(전환기 설정의 `homes.company`, 기본
`~/.codex-work`)의 `config.toml`로 열리고, `install.sh`가 이 파일이 없을 때 공개 사본으로 만들어 둔다. 회사에서만 쓰는
MCP 서버 같은 값은 로그인 뒤 이 파일에 더한다.

## 2. 앱 설치 (Brewfile에 포함되지 않는 경우만 수동)

Brewfile로 대부분 설치되지만, GUI 앱 중 App Store 전용이거나 cask 미존재인 것은 수동:

- Scroll Reverser
- Maccy (클립보드 히스토리)
- Karabiner-Elements (키 리맵)
- Rectangle (윈도우 스냅)
- Obsidian
- KakaoTalk

## 3. macOS 시스템 설정

### 키보드 단축키
- **시스템 설정 → 키보드 → 키보드 단축키 → 앱 단축키**
- "게임 오버레이 표시"의 `Command+Esc` 제거 (IDE 포커스와 충돌)

## 4. IDE 단축키 (PyCharm / IntelliJ)

### Window → Active Tool Window
- Hide All Tool Windows: `Cmd+Esc`

### Editor Actions
- Focus Editor: `Cmd+5`

### Tool Windows
- Commit: `Cmd+2`
- Python Console: `Cmd+3`
- Terminal: `Cmd+4`

## 5. 시크릿/개인 파일 (수동 생성)

레포에는 올리지 않는 파일들. 필요 시 직접 만든다:

```bash
# Linear API 키 (daily-todo, save-document 등 옵시디언 연동 스킬 사용 시)
# 레포에는 이 스킬들을 포함하지 않았으니, 필요하면 개인 머신에만 추가.
# ~/.claude/linear_api_key
# ~/.claude/redash_config.json
```

## 6. 플러그인 설치 (Claude Code)

`claude` 실행 후:

```
/plugin marketplace add openai/codex-plugin-cc
/plugin install codex@openai-codex
/plugin install ralph-loop  # 선택
/plugin install everything-claude-code  # 선택
/plugin install slack  # 선택
/plugin install sentry  # 선택
/plugin install figma  # 선택
/plugin install pyright-lsp  # 선택
/reload-plugins
```

`~/.claude/settings.json`의 `enabledPlugins` 필드에 플러그인이 미리 명시되어 있으므로, 설치만 하면 자동 활성화된다.

## 7. VSCode 로컬 확장

`keybindings.json`의 Cmd+B가 쓰는 `gotoDeclarationOrUsages.run` 명령은 마켓플레이스에 없는 로컬 확장이라 Brewfile로 설치되지 않는다.

```bash
cd ~/git/mac-setup/vscode/extensions/goto-declaration-or-usages
npx --yes @vscode/vsce package --no-dependencies --allow-missing-repository --skip-license -o /tmp/goto-declaration-or-usages.vsix
code --install-extension /tmp/goto-declaration-or-usages.vsix --force
```

소스를 고쳤으면 `package.json`의 `version`을 올리고 같은 명령으로 다시 설치한 뒤 `Developer: Reload Window`.
