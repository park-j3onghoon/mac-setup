#!/bin/sh
# Claude Code UserPromptSubmit hook: `/bin/sh prompt_hook.sh <python>`. Every prompt runs it, so while no helper is
# typing into any session it ends at once without reading its input; otherwise <python> runs prompt_hook.py on the
# marks. The state folder is refresh_hook.py's: ACCOUNT_SWITCHER_STATE_DIR, else private/claude/account-switcher of
# this repository; the marks are in its MARKS folder (prompt_hook.py).
here=${0%/*}
marks=${ACCOUNT_SWITCHER_STATE_DIR:-$here/../../private/claude/account-switcher}/typing
for mark in "$marks"/*.json; do
    [ -e "$mark" ] && exec "$1" "$here/prompt_hook.py" "$marks"
    break
done
exit 0
