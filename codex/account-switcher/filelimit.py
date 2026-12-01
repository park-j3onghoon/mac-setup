"""Open-file capacity that new Codex processes inherit from the launcher or supervisor."""

import resource


def raise_file_limit():
    """새 Codex 프로세스의 용량을 보완하며 hard limit은 유지한다."""
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    target = 4096 if hard == resource.RLIM_INFINITY else min(4096, hard)
    if soft != resource.RLIM_INFINITY and soft < target:
        resource.setrlimit(resource.RLIMIT_NOFILE, (target, hard))
