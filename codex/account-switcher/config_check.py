"""공유 서버가 읽는 설정 파일을 지금 도는 공유 서버 버전이 읽을 수 있는지 도구 실행 뒤마다 확인한다(PostToolUse 훅).

설치된 codex가 새 버전이어도 공유 서버는 맡은 작업이 끝날 때까지 옛 버전으로 돈다. 그 사이 새 버전에서만 읽히는
설정을 넣으면 공유 서버의 account/read가 거절돼 자동 실행이 멈춘다(2026-12-08, 0.173.0이
features.multi_agent_v2.expose_spawn_agent_service_tier를 못 읽음). 설정을 바꾼 에이전트가 같은 턴에서 되돌리도록
도구 결과에 알린다. Codex 훅은 시스템 Python(3.9)으로 돌므로 표준 라이브러리와 base만 import한다.
"""

import fcntl
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile

from base import RUNTIME, STATE_FILE, read_record, save


CONFIG = RUNTIME / "config.toml"
# 마지막으로 검사한 설정 파일의 식별 정보와 서버 버전. 같으면 같은 문제를 한 번만 알린다.
STAMP = RUNTIME / "config-check.json"
# 12-08 실측: 0.173.0의 features list는 정상 설정에서 17ms에 끝난다.
CHECK_TIMEOUT_SECONDS = 5


def server_binary():
    """지금 공유 서버가 도는 버전과 그 바이너리. 공유 서버를 띄운 적이 없거나 그 패키지가 정리됐으면 None."""
    version = read_record(STATE_FILE).get("runtime_version")
    if not isinstance(version, str) or not version:
        return None
    binary = RUNTIME / "app-server-packages" / str(version) / "bin" / "codex"
    return (version, binary) if version and binary.exists() else None


def rejection(binary):
    """binary가 CONFIG를 읽지 못하면 그 오류 원문. 공유 홈의 상태 DB를 건드리지 않도록 설정만 복사한 빈 홈에서 읽는다."""
    with tempfile.TemporaryDirectory(prefix="codex-config-check-") as home:
        shutil.copyfile(CONFIG, Path(home) / "config.toml")
        result = subprocess.run([str(binary), "features", "list"], env=dict(os.environ, CODEX_HOME=home),
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
                                errors='replace', timeout=CHECK_TIMEOUT_SECONDS)
    return result.stderr.strip() if result.returncode else None


def check():
    """알릴 문장. 공유 서버가 없거나, 설정이 지난 검사 뒤 그대로거나, 서버가 읽을 수 있으면 None."""
    server = server_binary()
    if server is None:
        return None
    version, binary = server
    try:
        status = CONFIG.stat()
    except FileNotFoundError:
        return None
    try:
        binary_status = binary.stat()
        generation = [binary_status.st_ino, binary_status.st_ctime_ns]
    except FileNotFoundError:
        generation = None
    stamp = [status.st_ino, status.st_ctime_ns, status.st_mtime_ns, status.st_size, version, generation]
    if checked(stamp):
        return None
    with STAMP.with_suffix('.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if checked(stamp):
            return None
        try:
            error = rejection(binary)
        except FileNotFoundError:
            return None
        save(stamp, STAMP)
    if error is None:
        return None
    return (f"공유 Codex 서버 {version}이 {CONFIG.resolve()}를 읽지 못합니다. 이대로면 계정 조회가 실패해 "
            f"`codex` 자동 실행이 멈춥니다.\n\n{error}\n\n"
            f"설치된 새 버전에서만 읽히는 설정이면 지금 되돌리고, `codex --account-status`의 shared server가 그 버전이 "
            f"된 뒤 다시 넣으세요. 이 턴에서 설정을 바꾸지 않았다면 고치지 말고 사용자에게 이 내용을 알리세요.")


def checked(stamp):
    try:
        return json.loads(STAMP.read_text()) == stamp
    except (FileNotFoundError, ValueError):
        return False


if __name__ == "__main__":
    reason = check()
    if reason:
        print(json.dumps({"decision": "block", "reason": reason}, ensure_ascii=False))
