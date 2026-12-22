#!/usr/bin/env python3
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import subprocess
import sys

REPO = Path(__file__).resolve().parents[1]
RULE_CHECKS = ("verify.sh", "check-pair.sh", "check-layers.sh")
GATE = "claude/skills/engineering/app-develop"
PLAYWRIGHT = "codex/playwright"
SWITCHERS = ("claude/account-switcher", "codex/account-switcher")
SLOW_SUITE_INPUTS = {
    GATE: (GATE, "claude/settings.json", "codex/hooks.json"),
    PLAYWRIGHT: (PLAYWRIGHT,),
    "mac/git": ("mac/git",),
}
PARTS = {GATE: 6, "mac/git": 3, "claude/account-switcher": 3, "codex/account-switcher": 3}
JOBS_AT_ONCE = 8
RUN_PART = """
import sys, unittest

def cases(suite):
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            yield from cases(item)
        else:
            yield item

start, part, parts = sys.argv[1], int(sys.argv[2]), int(sys.argv[3])
found = list(cases(unittest.defaultTestLoader.discover(start, "test_*.py")))
result = unittest.TextTestRunner().run(unittest.TestSuite(found[part::parts]))
sys.exit(not (found and result.wasSuccessful()))
"""


def git(*args):
    return subprocess.run(["git", *args], cwd=REPO, check=True, capture_output=True, text=True).stdout.splitlines()


def folders_with(files, pattern):
    return sorted({str(Path(name).parent) for name in files if Path(name).match(pattern)})


def find_jobs(files, skipped):
    jobs = [(name, ["bash", f"scripts/{name}"], ".") for name in RULE_CHECKS]
    suites = [(folder, ".") for folder in folders_with(files, "test_*.py") if not folder.startswith(SWITCHERS[0])]
    suites += [(root, tests) for root in SWITCHERS for tests in ("tests", "switchcore/tests") if (REPO / root / tests).is_dir()]
    for root, tests in suites:
        parts = PARTS.get(root, 1)
        for part in range(parts):
            command = [sys.executable, "-c", RUN_PART, tests, str(part), str(parts)]
            jobs.append((f"{root} {tests} {part + 1}/{parts}", command, root))
    jobs += [(f"{folder} node", ["node", "--test"], folder) for folder in folders_with(files, "*.test.mjs")]
    return [job for job in jobs if job[2] not in skipped]


def run(job):
    name, command, folder = job
    result = subprocess.run(command, cwd=REPO / folder, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True, errors="replace")
    return name, result.returncode, result.stdout


def main(base=None):
    base = base or git("merge-base", "origin/HEAD", "HEAD")[0]
    changed = git("diff", "--name-only", base)
    skipped = {suite for suite, inputs in SLOW_SUITE_INPUTS.items()
               if not any(f"{name}/".startswith(f"{path}/") for name in changed for path in inputs)}
    if PLAYWRIGHT not in skipped and not (REPO / PLAYWRIGHT / "node_modules").is_dir():
        subprocess.run(["npm", "ci"], cwd=REPO / PLAYWRIGHT, check=True)
    with ThreadPoolExecutor(JOBS_AT_ONCE) as pool:
        results = list(pool.map(run, find_jobs(git("ls-files"), skipped)))
    failed = [(name, output) for name, code, output in results if code]
    for name, output in failed:
        print(f"== {name} 실패\n{output}")
    if skipped:
        print(f"관련 파일이 바뀌지 않아 건너뜀: {', '.join(sorted(skipped))}")
    print(f"검사 {len(results)}개 가운데 {len(failed)}개 실패" if failed else f"검사 {len(results)}개 통과")
    return bool(failed)


if __name__ == "__main__":
    sys.exit(main(*sys.argv[1:]))
