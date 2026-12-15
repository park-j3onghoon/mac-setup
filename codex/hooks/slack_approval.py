"""Require a fresh chat approval for outgoing Slack requests except registered review bot calls, bot mentions and agent question channels."""

import hashlib
import json
from pathlib import Path
import re
import sys
from urllib.parse import quote


ACTIONS = {
    "sendmessage": "즉시 전송",
    "postmessage": "즉시 전송",
    "replytothread": "답글 전송",
    "schedulemessage": "예약 전송",
    "editmessage": "메시지 수정",
    "completefileupload": "파일 공유",
}
APPROVALS = {"보내줘", "보내주세요", "전송 승인", "승인"}
REVIEW_REQUEST = re.compile(
    r"(?P<mentions>(?:<@U[A-Z0-9]+> )+)(?:(?P<command>(?!<@)\S+) )?"
    r"https://github\.com/(?P<organization>[A-Za-z0-9-]+)/(?!\.{1,2}/)[A-Za-z0-9_.-]+/pull/[1-9][0-9]*"
)


def is_review_request(args):
    if args.keys() != {"channel_id", "message"} or not isinstance(args["message"], str):
        return False
    match = REVIEW_REQUEST.fullmatch(args["message"])
    if not match:
        return False
    policy_file = Path.home() / "git/mac-setup/private/codex/hooks/slack-review-bots.json"
    try:
        policy = json.loads(policy_file.read_text())
        commands = policy["channels"][args["channel_id"]]["bots"]
        organizations = policy.get("organizations", [policy.get("organization")])
        mentions = [mention[2:-1] for mention in match["mentions"].split()]
        return (isinstance(organizations, list) and match["organization"] in organizations
                and isinstance(commands, dict) and len(set(mentions)) == len(mentions)
                and all(bot in commands and commands[bot] == match["command"] for bot in mentions))
    except (OSError, ValueError, KeyError, TypeError):
        return False


def is_agent_question_channel(args):
    """Agents may post to the user's question channel, a top-level message or a thread reply, without a preview."""
    policy_file = Path.home() / "git/mac-setup/private/codex/hooks/slack-agent-question-channels.json"
    try:
        channels = json.loads(policy_file.read_text())["channels"]
        return (isinstance(channels, list) and args.get("channel_id") in channels
                and args.keys() <= {"channel_id", "message", "thread_ts"})
    except (OSError, ValueError, KeyError, TypeError):
        return False


BOT_MENTIONS = re.compile(r"(?:<@(U[A-Z0-9]+)> ?)+")


def is_bot_mention_request(args):
    """In a bot mention channel, a message or thread reply that starts by mentioning AI bots skips the preview.

    AI bots are every bot in slack-review-bots.json plus the extra `bots` of slack-bot-mention-channels.json.
    """
    hooks = Path.home() / "git/mac-setup/private/codex/hooks"
    try:
        policy = json.loads((hooks / "slack-bot-mention-channels.json").read_text())
        review = json.loads((hooks / "slack-review-bots.json").read_text())["channels"]
        channels, extra = policy["channels"], policy.get("bots", [])
        if not (isinstance(channels, list) and isinstance(extra, list) and isinstance(review, dict)):
            return False
        bots = set(extra).union(*(channel["bots"] for channel in review.values()))
        message = args["message"]
        match = BOT_MENTIONS.match(message) if isinstance(message, str) else None
        return (args["channel_id"] in channels and match is not None
                and args.keys() <= {"channel_id", "message", "thread_ts"}
                and set(re.findall(r"<@(U[A-Z0-9]+)>", match.group())) <= bots)
    except (OSError, ValueError, KeyError, TypeError):
        return False


def deny(reason):
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse",
                                   "permissionDecision": "deny", "permissionDecisionReason": reason}}


def render_preview(action, args):
    fields = dict(args)
    channel = fields.pop("channel_id", None) or fields.pop("channel", None)
    if not isinstance(channel, str) or not channel:
        raise ValueError("Slack 전송 대상을 확인할 수 없습니다.")
    if action == "completefileupload":
        body = fields.pop("initial_comment", "")
    elif "message" in fields:
        body = fields.pop("message")
    else:
        body = fields.pop("text", None)
    if isinstance(body, dict) and action == "editmessage":
        body = json.dumps(body, ensure_ascii=False, indent=2, sort_keys=True)
    if not isinstance(body, str):
        raise ValueError("Slack 초안 본문을 확인할 수 없습니다.")

    heading = f"Slack {ACTIONS[action]} 승인 요청입니다. 진행하려면 `보내줘`라고 답해 주세요."
    if fields:
        heading += "\n전송 옵션 " + json.dumps(fields, ensure_ascii=False, sort_keys=True)
    url = "https://slack.com/app_redirect?channel=" + quote(channel, safe="")
    # A Slack code sample must not close the preview's Markdown fence.
    fence = "`" * max(3, 1 + max(map(len, re.findall(r"`+", body)), default=0))
    return f"{heading}\n\n---\n## Slack 초안\n게시할 곳: {url}\n{fence}text\n{body}\n{fence}"


def chat_message(row, session, turn):
    """Only visible assistant replies and user input can form a preview/approval pair."""
    if row.get("type") == "response_item":
        msg = row["payload"]
        if msg.get("type") != "message":
            return None
        role = msg.get("role")
        if role == "assistant" and msg.get("phase") not in (None, "final_answer"):
            return None
        content_type = {"user": "input_text", "assistant": "output_text"}.get(role)
        identity = msg.get("id")
        if role == "user":
            meta = msg.get("internal_chat_message_metadata_passthrough") or {}
            origin = meta.get("content_item_metadata") or []
            if (not turn or meta.get("turn_id") != turn or meta.get("content_item_kinds") != ["user.text"]
                    or len(origin) != 1 or origin[0].get("provenance", {}).get("type") != "user"):
                identity = None
    elif row.get("type") in {"assistant", "user"}:
        if row.get("isMeta") or row.get("isSidechain") or row.get("toolUseResult") is not None:
            return None
        msg = row["message"]
        role = row["type"]
        if msg.get("role") != role:
            return None
        identity = row.get("uuid")
        if role == "user" and (row.get("origin", {}).get("kind") != "human"
                               or row.get("sessionId") != session or row.get("isCompactSummary")):
            identity = None
        content_type = "text"
    else:
        return None
    if role not in {"user", "assistant"}:
        return None
    content = msg["content"]
    if isinstance(content, str):
        return role, content, identity
    if role == "user" and any(block.get("type") == "tool_result" for block in content):
        return None
    parts = [block["text"] for block in content if block.get("type") == content_type]
    if not parts and role == "assistant":
        return None
    return role, "\n".join(parts), identity


def approved_reply(path, preview, session, turn):
    # Rollouts can be very large. A preview outside this window must be shown again.
    with path.open("rb") as stream:
        size = stream.seek(0, 2)
        start = max(0, size - 1024 * 1024)
        stream.seek(start)
        if start:
            stream.readline()
        previous = ""
        approval = None
        for line in stream:
            message = chat_message(json.loads(line), session, turn)
            if message is None:
                continue
            role, body, identity = message
            if role == "assistant":
                previous = body.rstrip()
            else:
                approval = None
                prefix, match, suffix = previous.rpartition(preview)
                if (body.strip() in APPROVALS and match and not suffix
                        and (not prefix or prefix.endswith("\n")) and "## Slack 초안" not in prefix):
                    approval = identity
                previous = ""
        return approval


def decision(payload, action):
    if action not in ACTIONS or payload.get("hook_event_name") != "PreToolUse":
        return None
    args = payload["tool_input"]
    if not isinstance(args, dict):
        return deny("Slack 전송 인자를 확인할 수 없습니다.")
    if action == "sendmessage" and (is_review_request(args) or is_agent_question_channel(args)
                                    or is_bot_mention_request(args)):
        return None
    if action == "completefileupload" and not args.get("channel_id"):
        return None
    try:
        preview = render_preview(action, args)
    except ValueError as error:
        return deny(str(error))
    reason = ("전송을 보류했습니다. 채널 이름이나 DM 수신자와 함께 아래 초안 하나를 이 대화에 그대로 "
              "보여 주고 사용자의 답을 기다리세요.\n\n" + preview)
    try:
        session = payload.get("session_id")
        if not session or not payload.get("transcript_path"):
            return deny(reason)
        approval = approved_reply(Path(payload["transcript_path"]), preview, session, payload.get("turn_id"))
        if not approval:
            return deny(reason)
        state = Path.home() / ".local/state/slack-send-approvals"
        state.mkdir(parents=True, mode=0o700, exist_ok=True)
        # One approval can release exactly one call, including concurrent retries.
        key = hashlib.sha256(approval.encode()).hexdigest()
        try:
            (state / key).touch(mode=0o600, exist_ok=False)
        except FileExistsError:
            return deny(reason)
    except (KeyError, ValueError, TypeError, AttributeError, OSError):
        return deny(reason)
    return None


if __name__ == "__main__":
    from permissions import mcp_key

    if sys.argv[1:2] == ["--preview"]:
        if len(sys.argv) != 3:
            sys.exit("사용법: slack_approval.py --preview <Slack MCP 도구 이름>")
        key = mcp_key(sys.argv[2])
        if not key or key[0] != "slack" or key[1] not in ACTIONS:
            sys.exit("지원하지 않는 Slack 전송 도구입니다.")
        print(render_preview(key[1], json.load(sys.stdin)))
        sys.exit(0)

    try:
        payload = json.load(sys.stdin)
        key = mcp_key(payload["tool_name"])
        result = decision(payload, key[1]) if key and key[0] == "slack" else None
        if result:
            print(json.dumps(result, ensure_ascii=False))
    except (KeyError, ValueError, TypeError, AttributeError, OSError):
        print(json.dumps(deny("Slack 전송 요청을 확인할 수 없습니다."), ensure_ascii=False))
