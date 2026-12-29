"""이 프로세스를 PID 그대로 일반 launchd 작업 우선순위의 프로그램으로 바꾼다.

launchd는 감독을 Background 작업으로 띄우고 macOS는 그 프로세스 종류를 모든 자식에게 물려준다.
그래서 공유 서버와 그 세션이 실행하는 명령까지 백그라운드 우선순위(ps PRI 4)로 돈다. 터미널에서
띄운 Codex는 PRI 31이다. exec 때 새 프로세스 종류를 주거나 프로세스 자신이 풀어야 올라간다.
부모가 부르는 setpriority(PRIO_DARWIN_PROCESS, pid, 0)와 `taskpolicy -B -p pid`로는 PRI 4 그대로다
(macOS 26.5, 2026-12-01 실측).
"""

import ctypes
import os
import signal
import sys

# <sys/resource.h>, <spawn.h>, xnu bsd/sys/spawn.h
PRIO_DARWIN_PROCESS = 4
POSIX_SPAWN_SETEXEC = 0x0040
POSIX_SPAWN_PROC_TYPE_DAEMON_STANDARD = 0x0300


def exec_at_normal_priority(arguments):
    # `taskpolicy -b`처럼 물려받은 darwinbg는 이 프로세스 자신의 것이라 스스로만 풀 수 있다.
    os.setpriority(PRIO_DARWIN_PROCESS, 0, 0)
    # Python은 시작할 때 SIGPIPE와 SIGXFSZ를 무시로 두고 exec은 무시한 신호를 그대로 넘긴다.
    # subprocess.Popen(restore_signals=True)처럼 기본 처리로 되돌려 서버와 그 명령이 물려받지 않게 한다.
    for number in (signal.SIGPIPE, signal.SIGXFSZ):
        signal.signal(number, signal.SIG_DFL)
    libc = ctypes.CDLL('/usr/lib/libSystem.B.dylib', use_errno=True)
    attributes = ctypes.c_void_p()
    attr = ctypes.byref(attributes)
    def check(error):
        if error:
            raise OSError(error, f'{os.strerror(error)}: {arguments[0]}')
    check(libc.posix_spawnattr_init(attr))
    try:
        check(libc.posix_spawnattr_setflags(attr, ctypes.c_short(POSIX_SPAWN_SETEXEC)))
        check(libc.posix_spawnattr_setprocesstype_np(attr, POSIX_SPAWN_PROC_TYPE_DAEMON_STANDARD))
        argv = (ctypes.c_char_p * (len(arguments) + 1))(*map(os.fsencode, arguments), None)
        environment = [os.fsencode(f'{key}={value}') for key, value in os.environ.items()]
        envp = (ctypes.c_char_p * (len(environment) + 1))(*environment, None)
        check(libc.posix_spawn(None, os.fsencode(arguments[0]), None, attr, argv, envp))
    finally:
        libc.posix_spawnattr_destroy(attr)


if __name__ == '__main__':
    # 첫 인자는 감독이 연 보고 파이프다. exec에 성공하면 닫히고(close-on-exec), 실패하면 이유를 쓰고 끝난다.
    # 감독은 서버의 출력을 버리므로 이 파이프가 아니면 실패 이유가 남지 않는다.
    report = int(sys.argv[1])
    os.set_inheritable(report, False)
    try:
        exec_at_normal_priority(sys.argv[2:])
    except Exception as error:
        os.write(report, f'{type(error).__name__}: {error}'.encode())
        raise SystemExit(1)
