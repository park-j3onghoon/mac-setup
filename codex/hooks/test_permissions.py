from pathlib import Path
import unittest

import permissions


OP_RULES = ["Bash(op *)", "Bash(/opt/homebrew/bin/op *)"]


def denied(command, rules=OP_RULES):
    return permissions.denied_rule("Bash", {"command": command}, Path("/tmp"), rules)


class BashRuleTest(unittest.TestCase):
    def test_denies_op_however_the_shell_reaches_it(self):
        for command in [
            "op --version",
            "op item get x --reveal",
            "cd /tmp && op item get x",
            "/opt/homebrew/bin/op item get x --reveal",
            "op read op://vault/item/password | cat",
            "echo ok\nop item get x",
            "FOO=1 op item get x",
            "env op item get x",
            "env -i FOO=1 /opt/homebrew/bin/op item get x",
            "command op item get x",
            "exec op item get x",
            "nohup op item get x",
            "time op item get x",
            "nice -n 10 op item get x",
            "timeout 30 op item get x",
            "sudo -u root op item get x",
            "xargs -I{} op item get {} < ids",
            "bash -lc 'cd /tmp && op item get x'",
            "sh -c 'op item get x'",
            "eval 'op item get x'",
            'echo "$(op read op://vault/item/password)"',
            "echo $(op read op://vault/item/password)",
            "echo `op read op://vault/item/password`",
            "(echo a); op item get x",
            "diff <(op read op://vault/item/password) notes.txt",
            "o\\\np item get x",
            "bash <<'EOF'\nop item get x\nEOF",
            "bash <<< 'op item get x'",
            "if true; then op item get x; fi",
            "for i in 1; do op item get x; done",
            "while true; do op read x; done",
            "{ op item get x; }",
            "! op item get x",
        ]:
            with self.subTest(command=command):
                self.assertEqual(denied(command), "Bash(op *)")

    def test_allows_commands_that_only_mention_op(self):
        for command in [
            "echo ok",
            "node ~/git/mac-setup/codex/playwright/login-1password.mjs https://example.com/login",
            "git commit -m 'fix the /op path note'",
            "command -v op",
            "grep -n 'op ' notes.txt",
            "git commit -F - <<'EOF'\nop item get is denied now\nEOF",
            "git commit -m \"$(cat <<'EOF'\nop item get is denied now\nEOF\n)\"",
            "python3 - <<'EOF'\nfor op in ops:\n    op = op.strip()\nEOF",
            'bash notes.sh "don\'t"',
        ]:
            with self.subTest(command=command):
                self.assertIsNone(denied(command))


class ReadRuleTest(unittest.TestCase):
    def test_reads_a_path_in_a_command_after_a_newline(self):
        rule = "Read(~/.ssh/**)"

        self.assertEqual(denied("echo x\ncat ~/.ssh/id_rsa", [rule]), rule)


if __name__ == "__main__":
    unittest.main()
