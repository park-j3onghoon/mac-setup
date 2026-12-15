import concurrent.futures
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


HOOKS = Path(__file__).resolve().parent
SEND = "mcp__codex_apps__slack_slack_send_message"
ARGS = {"channel_id": "C123", "message": "첫 줄\n```\n둘째 줄"}


class SlackApprovalTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.log = self.home / "session.jsonl"
        self.log.touch()

    def call(self, tool=SEND, args=None, script="permissions.py"):
        payload = {"hook_event_name": "PreToolUse", "cwd": str(self.home),
                   "session_id": "session", "turn_id": "turn", "transcript_path": str(self.log),
                   "tool_name": tool, "tool_input": ARGS if args is None else args}
        result = subprocess.run([sys.executable, str(HOOKS / script)], input=json.dumps(payload),
                                text=True, capture_output=True, env={**os.environ, "HOME": str(self.home)})
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout or "{}").get("hookSpecificOutput", {})

    def preview(self, **kwargs):
        decision = self.call(**kwargs)
        self.assertEqual(decision.get("permissionDecision"), "deny")
        return decision["permissionDecisionReason"].split("\n\n", 1)[1]

    def reply(self, preview, reply="보내줘", claude=False, provenance=None, turn="turn"):
        for role, message in (("assistant", preview), ("user", reply)):
            if claude:
                row = {"type": role, "uuid": role, "sessionId": "session", "message": {
                    "role": role, "content": [{"type": "text", "text": message}]}}
                row["origin"] = {"kind": provenance or "human"}
            else:
                kind = "input_text" if role == "user" else "output_text"
                row = {"type": "response_item", "timestamp": role, "payload": {
                    "type": "message", "role": role, "id": role,
                    "phase": "final_answer" if role == "assistant" else None,
                    "content": [{"type": kind, "text": message}]}}
                row["payload"]["internal_chat_message_metadata_passthrough"] = {
                    "turn_id": turn, "content_item_kinds": ["user.text"],
                    "content_item_metadata": [{"provenance": {"type": provenance or "user"}}]}
            with self.log.open("a") as stream:
                print(json.dumps(row), file=stream)

    def test_exact_approved_send_can_run_once_even_concurrently(self):
        preview = self.preview()
        self.assertIn("C123", preview)
        self.assertIn(ARGS["message"], preview)
        self.reply(preview)
        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            results = list(pool.map(lambda _: self.call(), range(2)))
        self.assertCountEqual([r.get("permissionDecision") for r in results], [None, "deny"])

    def test_destination_content_operation_and_options_are_bound(self):
        self.reply(self.preview())
        for args in (dict(ARGS, channel_id="D123"), dict(ARGS, message="수정됨"),
                     dict(ARGS, thread_ts="1.2"), dict(ARGS, reply_broadcast=True)):
            self.assertEqual(self.call(args=args)["permissionDecision"], "deny")
        self.assertEqual(self.call(tool=SEND.replace("send_", "schedule_"),
                                   args=dict(ARGS, post_at=2000000000))["permissionDecision"], "deny")
        self.assertEqual(self.call(), {})

    def test_claude_message_requires_explicit_approval(self):
        tool = "mcp__claude_ai_Slack__slack_send_message"
        kwargs = {"tool": tool, "script": "slack_approval.py"}
        preview = self.preview(**kwargs)
        self.reply(preview, "보내지 마", claude=True)
        self.assertEqual(self.call(**kwargs)["permissionDecision"], "deny")
        self.reply(preview, claude=True)
        self.assertEqual(self.call(**kwargs), {})

    def test_file_sharing_and_edits_require_preview_but_private_draft_and_reads_pass(self):
        for action, args in (("edit_message", dict(ARGS, message={"markdown_text": "수정"}, message_id="1.2")),
                             ("complete_file_upload", {"channel_id": "C123", "file_id": "F123"})):
            self.assertIn("C123", self.preview(tool=SEND.replace("send_message", action), args=args))
        for action, args in (("complete_file_upload", {"file_id": "F123"}),
                             ("send_message_draft", ARGS), ("read_channel", {"channel_id": "C123"})):
            self.assertEqual(self.call(tool=SEND.replace("send_message", action), args=args), {})

    def test_missing_or_unreadable_transcript_blocks(self):
        self.log.unlink()
        self.assertEqual(self.call()["permissionDecision"], "deny")

    def test_only_registered_review_bot_calls_skip_the_preview(self):
        policy = self.home / "git/mac-setup/private/codex/hooks/slack-review-bots.json"
        policy.parent.mkdir(parents=True)
        channels = {"C123": {"bots": {"U111": None, "U222": None, "U333": None,
                                      "U444": "/review", "U666": "리뷰요청"}},
                    "C789": {"bots": {"U555": None}}}
        policy.write_text(json.dumps({"organization": "example", "channels": channels}))
        url = "https://github.com/example/repo/pull/42"
        args = {"channel_id": "C123", "message": "<@U111> <@U222> " + url}
        self.log.unlink()
        for script in ("permissions.py", "slack_approval.py"):
            self.assertEqual(self.call(args=args, script=script), {})
            self.assertEqual(self.call(args={"channel_id": "C123", "message": "<@U444> /review " + url},
                                       script=script), {})
        policy.write_text(json.dumps({"organizations": ["example", "example-works"], "channels": channels}))
        for owner in ("example", "example-works"):
            pr = url.replace("/example/", "/" + owner + "/")
            for channel_id, prefix in (("C123", "<@U111>"), ("C123", "<@U222>"), ("C123", "<@U333>"),
                                       ("C123", "<@U111> <@U222> <@U333>"), ("C123", "<@U444> /review"),
                                       ("C789", "<@U555>"), ("C123", "<@U666> 리뷰요청")):
                with self.subTest(owner=owner, prefix=prefix):
                    self.assertEqual(self.call(args={"channel_id": channel_id, "message": prefix + " " + pr}), {})
        for change in ({"channel_id": "C789"}, {"channel_id": "D123"}, {"thread_ts": "1.2"},
                       {"draft_id": "123"}, {"message": "<@U111> <@U999> " + url},
                       {"message": "<@U111> /review " + url}, {"message": "<@U111> " + url + "\nhello"},
                       {"message": "<@U111> " + url.replace("example", "other")},
                       {"message": "<@U111> " + url + "?comment=1"},
                       {"message": "<@U666> " + url},
                       {"message": "<@U666> /review " + url},
                       {"message": "<@U666> 리뷰요청 해주세요 " + url},
                       {"message": "<@U666> <@U111> " + url},
                       {"message": "<@U444> <@U111> /review " + url}):
            with self.subTest(change=change):
                self.assertEqual(self.call(args={**args, **change})["permissionDecision"], "deny")
        self.assertEqual(self.call(tool=SEND.replace("send_", "schedule_"), args=args)["permissionDecision"],
                         "deny")
        list_form = {"C123": {"bots": ["U111", "U222"]}}
        for contents in ("", "{}", json.dumps({"organizations": "example-works", "channels": channels}),
                         json.dumps({"organizations": ["example"], "channels": list_form})):
            policy.write_text(contents)
            self.assertEqual(self.call(args=args)["permissionDecision"], "deny")
        policy.unlink()
        self.assertEqual(self.call(args=args)["permissionDecision"], "deny")

    def test_ai_bot_mentions_in_registered_channels_skip_the_preview(self):
        hooks = self.home / "git/mac-setup/private/codex/hooks"
        hooks.mkdir(parents=True)
        (hooks / "slack-review-bots.json").write_text(json.dumps(
            {"organizations": ["example"], "channels": {"C789": {"bots": {"U111": None, "U222": "/review"}}}}))
        policy = hooks / "slack-bot-mention-channels.json"
        policy.write_text(json.dumps({"channels": ["C123"], "bots": ["U333"]}))
        self.log.unlink()
        for script in ("permissions.py", "slack_approval.py"):
            for args in ({"channel_id": "C123", "message": "<@U111> <@U333> 배포 점검 부탁\n- 둘째 줄"},
                         {"channel_id": "C123", "message": "<@U222> 이어서", "thread_ts": "1.2"}):
                with self.subTest(script=script, args=args):
                    self.assertEqual(self.call(args=args, script=script), {})
        for args in ({"channel_id": "C789", "message": "<@U111> 점검"},
                     {"channel_id": "C123", "message": "<@U111> <@U999> 점검"},
                     {"channel_id": "C123", "message": "점검 <@U111>"},
                     {"channel_id": "C123", "message": "<@U111> 점검", "reply_broadcast": True},
                     {"channel_id": "C123", "message": "<@U111> 점검", "draft_id": "123"}):
            with self.subTest(args=args):
                self.assertEqual(self.call(args=args)["permissionDecision"], "deny")
        for contents in ("", "{}", json.dumps({"channels": "C123"}), json.dumps({"channels": ["C123"], "bots": "U333"})):
            policy.write_text(contents)
            self.assertEqual(self.call(args={"channel_id": "C123", "message": "<@U333> 점검"})["permissionDecision"],
                             "deny")

    def test_agent_question_channel_messages_and_thread_replies_skip_the_preview(self):
        policy = self.home / "git/mac-setup/private/codex/hooks/slack-agent-question-channels.json"
        policy.parent.mkdir(parents=True)
        policy.write_text(json.dumps({"channels": ["C123"]}))
        self.log.unlink()
        for script in ("permissions.py", "slack_approval.py"):
            self.assertEqual(self.call(args={"channel_id": "C123", "message": "질문"}, script=script), {})
            self.assertEqual(self.call(args={"channel_id": "C123", "message": "후속 질문", "thread_ts": "1.2"},
                                       script=script), {})
        for args in ({"channel_id": "C789", "message": "질문"},
                     {"channel_id": "C123", "message": "질문", "reply_broadcast": True},
                     {"channel_id": "C123", "message": "질문", "draft_id": "123"}):
            with self.subTest(args=args):
                self.assertEqual(self.call(args=args)["permissionDecision"], "deny")
        self.assertEqual(self.call(tool=SEND.replace("send_", "schedule_"),
                                   args={"channel_id": "C123", "message": "질문"})["permissionDecision"], "deny")
        for contents in ("", "{}", json.dumps({"channels": "C123"})):
            policy.write_text(contents)
            self.assertEqual(self.call(args={"channel_id": "C123", "message": "질문"})["permissionDecision"], "deny")

    def test_synthetic_or_stale_user_messages_and_ambiguous_previews_cannot_approve(self):
        preview = self.preview()
        for options in ({"provenance": "harness"}, {"claude": True, "provenance": "task-notification"},
                        {"turn": "previous-turn"}):
            self.reply(preview, **options)
            self.assertEqual(self.call()["permissionDecision"], "deny")
        self.reply(preview + "\n" + preview)
        self.assertEqual(self.call()["permissionDecision"], "deny")


if __name__ == "__main__":
    unittest.main()
