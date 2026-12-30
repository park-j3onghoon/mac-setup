#!/bin/sh
# The checker reconciles unknown scripts at the next user prompt.
set -eu
event=$(/usr/bin/jq -c 'select((.agent_id | not) and
  (.tool_name != "Bash" or ((.tool_input.command // "") | contains("worktree")))) |
  {session_id, hook_event_name, tool_name, tool_input: {command: .tool_input.command}}')
if [ -n "$event" ]; then
    exec /usr/bin/python3 -I -B "$(dirname "$0")/manager_session.py" <<EOF
$event
EOF
fi
