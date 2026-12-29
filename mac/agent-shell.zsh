# Claude Code가 띄운 셸(CLAUDECODE=1)에는 확인 질문에 답할 사람이 없어 common-aliases의 rm -i, cp -i, mv -i가 명령을 멈춘다.
# 지우기와 옮기기는 codex/hooks/rm_mv_temp_only.py 훅이 임시 폴더 안으로 제한한다.
if [[ -n $CLAUDECODE ]]; then
  unalias rm cp mv 2>/dev/null
fi

if [[ -o interactive && -n ${CMUX_SURFACE_ID:-} && -z ${CLAUDECODE:-}${CODEX_THREAD_ID:-} ]]; then
  DISABLE_AUTO_TITLE=true
  autoload -Uz add-zsh-hook
  cmux_shell_title() {
    local branch="$(git_current_branch)"
    local name="${PWD:t}${branch:+ - $branch}"
    print -rn -- $'\e]2;'"${name//[[:cntrl:]]/}"$'\a'
  }
  add-zsh-hook precmd cmux_shell_title
fi
