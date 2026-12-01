"""이 프로세스를 PID 그대로 일반 launchd 작업 우선순위의 프로그램으로 바꾼다.

launchd는 감독을 Background 작업으로 띄우고 macOS는 그 프로세스 종류를 모든 자식에게 물려준다.
그래서 공유 서버와 그 세션이 실행하는 명령까지 백그라운드 우선순위(ps PRI 4)로 돈다. 터미널에서
띄운 Codex는 PRI 31이다. exec 때 새 프로세스 종류를 주거나 프로세스 자신이 풀어야 올라간다.
부모가 부르는 setpriority(PRIO_DARWIN_PROCESS, pid, 0)와 `taskpolicy -B -p pid`로는 PRI 4 그대로다
(macOS 26.5, 2026-12-01 실측).
"""

import ctypes
import os
import sys

# <sys/resource.h>, <spawn.h>, xnu bsd/sys/spawn.h
PRIO_DARWIN_PROCESS = 4
POSIX_SPAWN_SETEXEC = 0x0040
POSIX_SPAWN_PROC_TYPE_DAEMON_STANDARD = 0x0300


def exec_at_normal_priority(arguments):
    # `taskpolicy -b`처럼 물려받은 darwinbg는 이 프로세스 자신의 것이라 스스로만 풀 수 있다.
    os.setpriority(PRIO_DARWIN_PROCESS, 0, 0)
    libc = ctypes.CDLL('/usr/lib/libSystem.B.dylib', use_errno=True)
    attributes = ctypes.c_void_p()
    libc.posix_spawnattr_init(ctypes.byref(attributes))
    libc.posix_spawnattr_setflags(ctypes.byref(attributes), ctypes.c_short(POSIX_SPAWN_SETEXEC))
    libc.posix_spawnattr_setprocesstype_np(ctypes.byref(attributes), POSIX_SPAWN_PROC_TYPE_DAEMON_STANDARD)
    argv = (ctypes.c_char_p * (len(arguments) + 1))(*map(os.fsencode, arguments), None)
    environment = [os.fsencode(f'{key}={value}') for key, value in os.environ.items()]
    envp = (ctypes.c_char_p * (len(environment) + 1))(*environment, None)
    error = libc.posix_spawn(None, os.fsencode(arguments[0]), None, ctypes.byref(attributes), argv, envp)
    raise OSError(error, f'{os.strerror(error)}: {arguments[0]}')


if __name__ == '__main__':
    exec_at_normal_priority(sys.argv[1:])
