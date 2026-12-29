#!/bin/bash
# /refresh-session이 부른다. 지금 세션(Claude Code·Codex)을 끄고 새 프로세스로 다시 띄워 첫 프롬프트를 잇는다.
# 사용:
#   restart.sh tab           <디렉토리> <에이전트 명령> <첫 프롬프트>
#   restart.sh restart       <디렉토리> <세션 pid> <에이전트 명령> <첫 프롬프트>
#   restart.sh codex-tab     <디렉토리> <첫 프롬프트>
#   restart.sh codex-restart <디렉토리> <첫 프롬프트>
# <에이전트 명령>은 첫 프롬프트 앞까지의 명령이다(`claude --model opus --effort max --permission-mode auto`, `codex`).
# codex-*는 에이전트 명령(`codex`)과 세션 pid(`$CMUX_CODEX_PID`)를 스크립트가 채운다. 명령 틀에 글자 그대로 둔 `'codex'` 인자를 Codex 모델이 빠뜨린다.
# tab은 새 탭에서 칠 명령을 클립보드에 넣고 출력한다. restart는 세션 종류에 따라 다시 띄우고 사용자에게 보일 줄을 출력한다.
#   Claude Code 백그라운드 세션: 새 백그라운드 세션을 띄우고, 이 세션은 턴이 끝나면 claude stop한다.
#     claude respawn은 붙어 있던 화면을 떼어 내서(이어서 입력할 곳이 사라진다) 쓰지 않는다.
#   cmux 탭의 Claude Code 세션: 턴이 끝나면 SIGTERM으로 끝내고, 같은 탭 셸에 재시작 명령을 입력한다.
#     /exit는 예약이나 백그라운드 작업이 있으면 「Background work is running」 창에서 답을 기다려 쓰지 않는다.
#   cmux 탭의 Codex 세션: 이 탭에 /exit를 입력해 두고, 세션 프로세스가 끝나면 같은 탭 셸에 재시작 명령을 입력한다.
#   그 밖(세션 pid나 Claude Code 세션 종류를 확인하지 못한 경우 포함): 재시작 명령을 클립보드에 넣는다.
# 턴이 끝나기를 기다리는 일은 떼어 낸 프로세스가 하고, 그 기록은 ~/.claude/state/refresh-session/restart.log에 남는다.
set -euo pipefail

state_dir="$HOME/.claude/state/refresh-session"
log="$state_dir/restart.log"
# 턴이 끝나거나 세션 프로세스가 꺼지기를 기다리는 한도(초)
wait_limit=600

main() {
	local mode=${1:-}
	shift || true
	case $mode:$# in
	tab:3) copy_tab_command "$@" ;;
	restart:4) restart "$@" ;;
	codex-tab:2) copy_tab_command "$1" codex "$2" ;;
	codex-restart:2) restart "$1" "${CMUX_CODEX_PID:-}" codex "$2" ;;
	stop-when-idle:2) stop_when_idle "$@" ;;
	end-when-idle:3) end_when_idle "$@" ;;
	type-after-exit:3) type_after_exit "$@" ;;
	*)
		echo "사용: restart.sh tab <디렉토리> <에이전트 명령> <첫 프롬프트> | restart <디렉토리> <세션 pid> <에이전트 명령> <첫 프롬프트> | codex-tab <디렉토리> <첫 프롬프트> | codex-restart <디렉토리> <첫 프롬프트>" >&2
		return 2
		;;
	esac
}

# copy_tab_command <디렉토리> <에이전트 명령> <첫 프롬프트>
copy_tab_command() {
	local cmd
	cmd=$(restart_command "$1" "$2" "$(quote "$3")")
	printf '%s' "$cmd" | pbcopy
	printf '%s\n' "$cmd"
}

# restart <디렉토리> <세션 pid> <에이전트 명령> <첫 프롬프트>
restart() {
	local dir=$1 pid=$2 agent=$3 prompt=$4 name=${3%% *} kind= id=
	# pid가 틀리면 기다리는 쪽이 곧바로 끝난 것으로 보고, 아직 도는 세션 입력칸에 명령을 친다.
	if [[ $pid =~ ^[0-9]+$ && $(ps -o command= -p "$pid" 2>/dev/null) == *"$name"* ]]; then
		# 세션을 끝내고 탭에 명령을 치는 일은 그 탭에서 도는 대화형 세션으로 확인될 때만 한다.
		# Claude Code agent view 목록 화면에 치면 새 세션이 생겨서 목록에서 종류를 확인한다.
		if [[ $name == claude ]]; then
			read -r kind id _ <<<"$(session_info pid "$pid" || true)" || true
		else
			kind=interactive
		fi
	fi
	if [[ $kind == background ]]; then
		restart_background "$dir" "$agent" "$prompt" "$id" "$pid"
	elif [[ $kind == interactive && -n ${CMUX_SURFACE_ID:-} ]]; then
		restart_in_tab "$dir" "$agent" "$prompt" "$pid"
	else
		copy_command "$dir" "$agent" "$prompt"
	fi
}

# restart_background <디렉토리> <에이전트 명령> <첫 프롬프트> <세션 id> <세션 pid>
restart_background() {
	local dir=$1 prompt=$3 id=$4 pid=$5 words settings out new
	read -r -a words <<<"$2"
	local args=(--bg -n "$(session_name "$prompt")" "${words[@]:1}")
	settings=$(agent_view_settings)
	[[ -z $settings ]] || args+=(--settings "$settings")
	out=$(cd "$dir" && claude "${args[@]}" -- "$prompt" 2>&1) || {
		echo "claude --bg 실패: $out" >&2
		return 1
	}
	new=$(sed -n 's/^backgrounded · \([0-9a-f]*\) · .*/\1/p' <<<"$out")
	if [[ -z $new ]]; then
		echo "claude --bg 출력에서 새 세션 id를 찾지 못해 이 세션을 멈추지 않았습니다: $out" >&2
		return 1
	fi
	detach stop-when-idle "$id" "$pid"
	printf '새 세션 %s(Claude Code %s)에서 `%s`를 실행합니다. ' "$new" "$(installed_version)" "$prompt"
	printf '이 세션은 이 턴이 끝나면 멈춥니다(`claude attach %s`로 다시 열 수 있습니다). ' "$id"
	echo "agent view에서 새 행을 여세요."
	[[ -n $settings ]] || echo "agent view의 cmux 설정을 찾지 못해 새 세션에는 cmux 알림이 없습니다."
}

# restart_in_tab <디렉토리> <에이전트 명령> <첫 프롬프트> <세션 pid>
restart_in_tab() {
	# 셸이 입력칸을 띄우기 전에 친 줄은 터미널이 1024바이트에서 자르고 Enter도 버린다. 첫 프롬프트는 파일에 두고 짧은 명령만 친다.
	local cmd prompt_file="$state_dir/prompt-$CMUX_SURFACE_ID.txt"
	mkdir -p "$state_dir"
	printf '%s' "$3" >"$prompt_file"
	cmd=$(restart_command "$1" "$2" "\"\$(< $(shell_path "$prompt_file"))\"")
	if [[ ${2%% *} == claude ]]; then
		detach end-when-idle "$4" "$CMUX_SURFACE_ID" "$cmd"
	else
		# Codex는 /exit를 받으면 곧바로 끝난다(원격 화면이면 턴은 서버에서 마저 돈다).
		cmux send --surface "$CMUX_SURFACE_ID" -- /exit >/dev/null
		cmux send-key --surface "$CMUX_SURFACE_ID" enter >/dev/null
		detach type-after-exit "$4" "$CMUX_SURFACE_ID" "$cmd"
	fi
	printf '세션을 끄고 같은 탭에서 다시 띄웁니다: `%s`\n' "$cmd"
}

# copy_command <디렉토리> <에이전트 명령> <첫 프롬프트>
copy_command() {
	local cmd
	cmd=$(restart_command "$1" "$2" "$(quote "$3")")
	printf '%s' "$cmd" | pbcopy
	printf '`/exit` 뒤 붙여 넣으세요. 클립보드에 복사했습니다: `%s`\n' "$cmd"
}

# stop_when_idle <세션 id> <세션 pid>: 그 세션의 턴이 끝나면 claude stop한다.
# 그 사이 다른 프로세스로 다시 떴거나 목록에서 빠졌으면 멈추지 않는다.
stop_when_idle() {
	local id=$1 pid=$2 info waited=0
	while ((waited < wait_limit)); do
		info=$(session_info id "$id" || true)
		case $info in
		"background $id $pid idle")
			if claude stop "$id"; then log "세션을 멈췄습니다: ${id}"; else notify "claude stop $id 실패"; fi
			return
			;;
		"background $id $pid "*) ;;
		*)
			notify "세션이 다른 프로세스로 바뀌었거나 목록에 없어 멈추지 않았습니다: ${id} (${info:-목록에 없음})"
			return
			;;
		esac
		sleep 2
		waited=$((waited + 2))
	done
	notify "세션 ${id}의 턴이 ${wait_limit}초 안에 끝나지 않아 멈추지 않았습니다. 직접 멈추려면: claude stop $id"
}

# end_when_idle <세션 pid> <cmux 탭> <명령>: 그 세션의 턴과 백그라운드 작업이 끝나면 세션을 끝내고, 그 탭 셸에 명령을 입력한다.
end_when_idle() {
	local pid=$1 cmd=$3 waited=0
	while kill -0 "$pid" 2>/dev/null; do
		if [[ $(session_info pid "$pid" || true) == "interactive "*" $pid idle" ]]; then
			kill -TERM "$pid" 2>/dev/null || true
			break
		fi
		if ((waited >= wait_limit)); then
			notify "세션(pid $pid)의 턴이나 백그라운드 작업이 ${wait_limit}초 안에 끝나지 않아 다시 띄우지 않았습니다: $cmd"
			return
		fi
		sleep 2
		waited=$((waited + 2))
	done
	type_after_exit "$@"
}

# type_after_exit <세션 pid> <cmux 탭> <명령>: 그 세션 프로세스가 끝나면 그 탭 셸에 명령을 입력한다.
type_after_exit() {
	local pid=$1 surface=$2 cmd=$3 waited=0
	while kill -0 "$pid" 2>/dev/null; do
		if ((waited >= wait_limit)); then
			notify "세션 프로세스(pid $pid)가 ${wait_limit}초 안에 끝나지 않아 다시 띄우지 않았습니다"
			return
		fi
		sleep 1
		waited=$((waited + 1))
	done
	# Enter를 따로 보내면 cmux가 글자를 넣고도 시간 초과로 실패를 돌려줄 때 Enter가 빠진다.
	if cmux send --surface "$surface" -- "$cmd\n" >/dev/null; then
		log "탭 ${surface}에 입력했습니다: $cmd"
	else
		notify "탭에 재시작 명령이 들어갔는지 확인하지 못했습니다. 세션이 뜨지 않았으면 치세요: $cmd"
	fi
}

# session_info <pid|id> <값>: claude agents --json에서 그 세션의 "kind id pid status"를 출력한다. 없으면 빈 출력이다.
session_info() {
	claude agents --json | /usr/bin/python3 -I -c '
import json, sys
key, value = sys.argv[1], sys.argv[2]
for s in json.load(sys.stdin):
    if str(s.get(key)) == value:
        print(s.get("kind"), s.get("id"), s.get("pid"), s.get("status"))
        break
' "$1" "$2"
}

# agent_view_settings: cmux가 이 탭의 claude(agent view)에 넘긴 --settings JSON을 출력한다. 찾지 못하면 빈 출력이다.
# claude --bg로 띄운 세션은 agent view의 설정을 받지 않아서, cmux 알림 훅을 이것으로 넘긴다.
agent_view_settings() {
	[[ -n ${CMUX_CLAUDE_PID:-} ]] || return 0
	ps -ww -o args= -p "$CMUX_CLAUDE_PID" 2>/dev/null | /usr/bin/python3 -I -c '
import json, re, sys
m = re.search(r" --settings (\{.*\})(?= --|\s*$)", sys.stdin.read())
if m:
    try:
        json.loads(m.group(1))
    except ValueError:
        sys.exit(0)
    print(m.group(1))
' || true
}

# session_name <첫 프롬프트>: 슬래시 명령이면 그 이름을, 아니면 refresh를 새 세션 이름으로 출력한다.
session_name() {
	local first=${1%%[[:space:]]*}
	if [[ $first =~ ^/([A-Za-z0-9:_-]+)$ ]]; then printf '%s' "${BASH_REMATCH[1]}"; else printf 'refresh'; fi
}

installed_version() {
	claude --version | cut -d' ' -f1
}

# restart_command <디렉토리> <에이전트 명령> <첫 프롬프트를 나타내는 셸 표현>: 셸에 칠 재시작 명령을 출력한다.
restart_command() {
	local words quoted=() w
	read -r -a words <<<"$2"
	for w in "${words[@]}"; do quoted+=("$(word "$w")"); done
	printf 'cd %s && %s -- %s' "$(shell_path "$1")" "${quoted[*]}" "$3"
}

# shell_path <경로>: 홈 아래이고 셸 특수 문자가 없으면 ~/…로, 아니면 작은따옴표로 감싸 출력한다.
shell_path() {
	local rest=${1#"$HOME"/}
	if [[ $rest != "$1" && $rest =~ ^[A-Za-z0-9._/-]+$ ]]; then printf '~/%s' "$rest"; else quote "$1"; fi
}

# word <글>: 셸 특수 문자가 없으면 그대로, 있으면 작은따옴표로 감싸 출력한다(opus[1m]의 []는 zsh glob이다).
word() {
	if [[ $1 =~ ^[A-Za-z0-9._:/=-]+$ ]]; then printf '%s' "$1"; else quote "$1"; fi
}

# quote <글>: 작은따옴표로 감싸고, 안의 '는 '\''로 바꾼다.
quote() {
	local sq="'" escaped="'\\''"
	printf "'%s'" "${1//"$sq"/$escaped}"
}

# detach <인자...>: 이 스크립트를 새 세션으로 떼어 돌린다. 세션이 멈추거나 끝나도 남는다.
# 자식이 새 세션이 된 뒤에 돌아온다: Codex는 명령이 끝나면 그 프로세스 그룹을 SIGKILL해서(0.168.0),
# 백그라운드 자식이 setsid 하기 전에 이 스크립트가 끝나면 같이 죽는다.
detach() {
	mkdir -p "$state_dir"
	/usr/bin/python3 -I -c '
import subprocess, sys
with open(sys.argv[1], "ab") as log:
    subprocess.Popen(sys.argv[2:], stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True)
' "$log" bash "$0" "$@"
}

log() {
	printf '%s %s\n' "$(date '+%F %T')" "$1"
}

# notify <글>: 로그에 남기고, cmux 안이면 알림으로도 띄운다.
notify() {
	log "$1"
	[[ -z ${CMUX_SURFACE_ID:-} ]] || cmux notify --title refresh-session --body "$1" >/dev/null 2>&1 || true
}

main "$@"
