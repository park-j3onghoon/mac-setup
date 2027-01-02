import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

import rm_mv_temp_only


HOOK = Path(__file__).resolve().parent / "rm_mv_temp_only.py"
REPO = Path(__file__).resolve().parents[2]


class TempOnlyTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.temp = folder.name

    def blocked(self, command, cwd=REPO):
        return rm_mv_temp_only.blocked_targets(command, str(cwd))

    def test_allows_removing_and_moving_files_inside_temp_folders(self):
        temp = self.temp
        for command in [
            f"rm -f {temp}/a.txt",
            f"/bin/rm -rf {temp}/d",
            f"\\rm -f {temp}/a 2>/dev/null",
            "rm -f /tmp/rm-mv-temp-only-test/x",
            'rm -rf "$TMPDIR/x"',
            f"D={temp}/d; rm -rf $D/x",
            f"mv {temp}/a {temp}/b",
            f"rm {temp}/*.png",
            f"find {temp} -name '*.png' -delete",
            f"find {temp} \\( -name a -o -name b \\) -exec rm -f {{}} \\;",
            f"unlink {temp}/a",
            f"bash -c 'rm -f {temp}/a'",
            f"timeout 5 rm -f {temp}/a",
            f"if [ -f {temp}/a ]; then rm {temp}/a; fi",
        ]:
            with self.subTest(command=command):
                self.assertEqual(self.blocked(command), [])

    def test_allows_only_the_temp_and_side_project_folders_under_plans(self):
        home = Path(os.path.realpath(self.temp))
        projects = home / "side-projects"
        projects.write_text("alice\n\ncarol\n")
        for patch in [
            mock.patch.dict(os.environ, {"HOME": str(home)}),
            mock.patch.object(rm_mv_temp_only, "TEMP_ROOTS", {str(home / "plans/temp")}),
            mock.patch.object(rm_mv_temp_only, "SIDE_PROJECTS", projects),
        ]:
            patch.start()
            self.addCleanup(patch.stop)

        for command in [
            "rm -rf ~/plans/temp/build-1",
            "rm -rf ~/plans/alice",
            "rm -rf ~/plans/carol-app/a",
            "rm -rf ~/plans/alice-login/notes/old.md",
            "mv ~/plans/alice-login/runs/held ~/plans/alice-login/runs/held-cut",
            "find ~/plans/alice-login -name '*.png' -delete",
        ]:
            with self.subTest(command=command):
                self.assertEqual(self.blocked(command), [])
        for command, target in [
            ("rm -rf ~/plans", "~/plans"),
            ("rm -rf ~/plans/*", "~/plans/*"),
            ("rm -rf ~/plans/temp", "~/plans/temp"),
            ("rm -rf ~/plans/temporary/a", "~/plans/temporary/a"),
            ("rm -rf ~/plans/bob-login/a", "~/plans/bob-login/a"),
            ("rm -rf ~/plans/work/alice/a", "~/plans/work/alice/a"),
            ("rm -rf ~/plans/alice-login/../work", "~/plans/alice-login/../work"),
            ("rm -rf ~/alice/a", "~/alice/a"),
            ("mv ~/plans/alice-login/a ~/plans/work/a", "~/plans/work/a"),
        ]:
            with self.subTest(command=command):
                self.assertEqual(self.blocked(command), [target])

        projects.unlink()
        self.assertEqual(self.blocked("rm -rf ~/plans/alice/a"), ["~/plans/alice/a"])

    def test_allows_only_what_is_inside_a_linked_worktree(self):
        home = Path(os.path.realpath(self.temp))
        worktree = home / "work/.worktrees/repo-a"
        (worktree / "src").mkdir(parents=True)
        (worktree / ".git").write_text("gitdir: elsewhere\n")
        (worktree / "linked").symlink_to(home / "work")
        (home / "work/.worktrees/clone/.git").mkdir(parents=True)
        for patch in [
            mock.patch.dict(os.environ, {"HOME": str(home)}),
            mock.patch.object(rm_mv_temp_only, "TEMP_ROOTS", set()),
        ]:
            patch.start()
            self.addCleanup(patch.stop)
        root = "~/work/.worktrees/repo-a"

        for command in [
            f"rm {root}/src/probe_test.go",
            f"rm -rf {root}/src {root}/.cache",
            f"rm {root}/*.log",
            f"mv {root}/a.go {root}/src/a.go",
            f"find {root}/src -name '*.tmp' -delete",
            f"rm {root}/linked",
        ]:
            with self.subTest(command=command):
                self.assertEqual(self.blocked(command), [])
        for target in [
            root, f"{root}/", f"{root}/.", f"{root}/src/..", "~/work/.worktrees", "~/work/.worktrees/*",
            f"{root}/.git", f"{root}/.GIT", f"{root}/.g*", f"{root}/../repo-b", f"{root}/linked/kept.txt",
            "~/work/.worktrees/clone/a.go", "~/work/.worktrees/plain/a.go", "~/work/deep/.worktrees/repo-a/a.go",
        ]:
            with self.subTest(target=target):
                self.assertEqual(self.blocked(f"rm -rf {target}"), [target])
        self.assertEqual(self.blocked(f"mv {root}/a.go ~/work/a.go"), ["~/work/a.go"])
        self.assertEqual(self.blocked(f"find {root} -name '*.tmp' -delete"), [root])

    def test_resolves_relative_paths_from_the_tool_working_folder(self):
        self.assertEqual(self.blocked("rm -f a.txt", cwd=self.temp), [])
        self.assertEqual(self.blocked("rm -f a.txt"), ["a.txt"])

    def test_ignores_commands_that_do_not_remove_or_move_files_on_this_mac(self):
        for command in [
            "git rm a.txt",
            "git mv a.txt b.txt",
            "adb shell rm /sdcard/x.mp4",
            'grep -rn "rm -rf" .',
            "echo rm README.md",
            "docker run --rm image",
            "cp README.md ~/x",
            "find . -name '*.py'",
            "command -v rm",
            "git commit -m \"$(cat <<'EOF'\nrm old files\nEOF\n)\"",
        ]:
            with self.subTest(command=command):
                self.assertEqual(self.blocked(command), [])

    def test_blocks_targets_outside_temp_folders(self):
        temp = self.temp
        for command, target in [
            ("rm -rf ~/x", "~/x"),
            (f"mv {temp}/a ~/b", "~/b"),
            (f"mv ~/a {temp}/b", "~/a"),
            ("unlink ~/x", "~/x"),
            ("find . -name '*.pyc' -delete", "."),
            (f"find {temp} -exec mv {{}} ~/y \\;", "~/y"),
            (f"find {temp} -exec echo {{}} \\; -exec rm {{}} ~/z \\;", "~/z"),
            ("timeout 5 rm ~/x", "~/x"),
            ("bash -c 'rm -rf ~/x'", "~/x"),
            ("bash <<'EOF'\nrm -rf ~/x\nEOF", "~/x"),
            ('echo "$(rm ~/x)"', "~/x"),
            ("for f in a; do rm ~/x; done", "~/x"),
            ("rm -rf /tmp", "/tmp"),
            ('rm -rf "$TMPDIR"', "$TMPDIR"),
            ("rm -rf /tmp/../Users", "/tmp/../Users"),
            (f"rm -f {temp}/a; rm -f README.md", "README.md"),
            ("rm -f a.txt # cleanup", "a.txt"),
        ]:
            with self.subTest(command=command):
                self.assertEqual(self.blocked(command), [target])

    def test_blocks_targets_the_shell_decides_while_running(self):
        temp = self.temp
        for command, target in [
            ("rm -rf $(cat list)", "$"),
            ('rm -f "$UNSET_IN_THIS_TEST/x"', "$UNSET_IN_THIS_TEST/x"),
            ('rm -f "${D:-/tmp}/x"', "${D:-/tmp}/x"),
            ("ls | xargs rm -f", "xargs rm"),
            (f"cd {temp} && rm -f a", "a"),
            (f"rm -f {temp}/{{a,b}}", f"{temp}/{{a,b}}"),
            (f"rm -f {temp}/*/x", f"{temp}/*/x"),
            ("rm -f ~other/x", "~other/x"),
        ]:
            with self.subTest(command=command):
                self.assertEqual(self.blocked(command), [target + rm_mv_temp_only.UNKNOWN])

    def test_resolves_links_in_the_folders_above_but_not_the_removed_link(self):
        link = os.path.join(self.temp, "link")
        os.symlink(REPO, link)

        self.assertEqual(self.blocked(f"rm -rf {link}/x"), [f"{link}/x"])
        self.assertEqual(self.blocked(f"rm -rf {link}/"), [f"{link}/"])
        self.assertEqual(self.blocked(f"rm {link}"), [])

    def test_hook_denies_a_claude_code_command_and_names_the_target(self):
        denied = json.loads(self.run_hook("rm -f README.md"))["hookSpecificOutput"]

        self.assertEqual(denied["permissionDecision"], "deny")
        self.assertIn("막은 대상: README.md.", denied["permissionDecisionReason"])
        self.assertIn("`! <명령>`", denied["permissionDecisionReason"])
        self.assertEqual(self.run_hook(f"rm -f {self.temp}/a"), "")

    def test_brief_denial_preserves_target_order_and_both_recovery_paths(self):
        output = self.run_hook("rm README.md draft.md README.md")
        reason = json.loads(output)["hookSpecificOutput"]["permissionDecisionReason"]

        self.assertLess(len(reason), 309)
        for detail in [
            "막은 대상: README.md, draft.md, README.md.", "/tmp", "$TMPDIR", "세션 scratchpad", "~/plans/temp", "~/plans/{사이드 프로젝트}*",
            "실행 시", "rm", "unlink", "find -delete", "mv", "변수", "$(...)", "xargs", "cd 뒤 상대 경로",
            "절대 경로", "그대로", "재시도", "경로와 이유", "사용자", "`! <명령>`", "직접 실행",
            "기다리지 말고 남은 일",
        ]:
            self.assertIn(detail, reason)

    def run_hook(self, command):
        payload = {"tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(REPO)}
        completed = subprocess.run([sys.executable, str(HOOK)], input=json.dumps(payload),
                                   capture_output=True, text=True, check=True)
        return completed.stdout


if __name__ == "__main__":
    unittest.main()
