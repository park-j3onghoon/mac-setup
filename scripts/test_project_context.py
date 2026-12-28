import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


SCRIPT = Path(__file__).with_name("project-context.py")


class ProjectContextTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.repo = self.root / "test project"
        (self.repo / ".git").mkdir(parents=True)

    def write(self, name, text="instructions"):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return path

    def context(self, *paths):
        return subprocess.check_output(
            [sys.executable, "-I", "-B", SCRIPT, *paths], cwd=self.repo, text=True
        ).splitlines()

    def test_parent_and_distinct_project_and_nested_instructions(self):
        parent = self.write("AGENTS.md")
        self.write("test project/AGENTS.md")
        extra = self.write("test project/CLAUDE.md", "extra")
        local = self.write("test project/.claude/CLAUDE.md", "local")
        nested = self.write("test project/sub/AGENTS.md")
        source = self.write("test project/sub/file.txt")

        lines = self.context(source, source.parent)

        self.assertEqual(lines, [str(parent), str(extra), str(local), str(nested)])

    def test_native_fallback_and_symlink_are_not_repeated(self):
        base = self.write("test project/CLAUDE.md")
        self.assertEqual(self.context(), [])
        (self.repo / "AGENTS.md").symlink_to(base.name)
        self.assertEqual(self.context(), [])

    def test_unlinked_skills_keep_their_invocation_policy(self):
        manual = self.write("test project/.claude/skills/manual/SKILL.md",
                            "---\nname: manual\ndisable-model-invocation: true\n---\n")
        auto = self.write("test project/.claude/skills/auto/SKILL.md", "---\nname: auto\n---\n")
        shared = self.write("test project/.claude/skills/shared/SKILL.md")
        target = self.repo / ".agents/skills/shared"
        target.parent.mkdir(parents=True)
        target.symlink_to(shared.parent)

        lines = self.context()

        self.assertEqual(lines, [f"skill: {auto}", f"explicit-only: {manual}"])

    def test_claude_rules_commands_and_distinct_local_skill_are_discoverable(self):
        rule = self.write("test project/.claude/rules/ui/view.md", "---\npaths: ['*.tsx']\n---\n")
        command = self.write("test project/.claude/commands/check/branch.md")
        primary = self.write("test project/.claude/skills/build/SKILL.md")
        self.write("test project/.codex/skills/build/SKILL.md", "older copy")

        lines = self.context()

        self.assertEqual(lines, [f"rule: {rule}", f"command: {command}", f"skill: {primary}"])

    def test_config_reads_long_documents_and_uses_claude_fallback(self):
        config = (SCRIPT.parents[1] / "codex/config.toml").read_text().split("[features]")[0]
        self.assertRegex(config, r'(?m)^project_doc_fallback_filenames = \["CLAUDE.md"\]$')
        limit = next(line for line in config.splitlines() if line.startswith("project_doc_max_bytes = "))
        self.assertGreaterEqual(int(limit.split("=")[1]), 128 * 1024)


if __name__ == "__main__":
    unittest.main()
