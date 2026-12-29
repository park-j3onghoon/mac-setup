"""launchd가 하루에 한 번 `codex update`를 실행하게 등록한다. Claude는 네이티브 설치의 자동 업데이트가 받는다.
설치 방법은 README.md에 있다."""
import os
import plistlib
import subprocess
from pathlib import Path

from profiles import BINARY

LABEL = 'local.codex-update'
# 이 시각에 잠들어 있었으면 launchd가 깨어날 때 한 번 실행한다.
DAILY_AT = {'Hour': 6, 'Minute': 17}
LOG_FILE = Path.home() / 'Library/Logs/codex-update.log'


def install_service():
    destination = Path.home() / f'Library/LaunchAgents/{LABEL}.plist'
    destination.parent.mkdir(parents=True, exist_ok=True)
    data = plistlib.dumps({
        'Label': LABEL,
        # 내려받는 동안 유휴 잠자기로 멈추지 않게 한다.
        'ProgramArguments': ['/usr/bin/caffeinate', '-i', str(BINARY), 'update'],
        'StartCalendarInterval': DAILY_AT, 'ProcessType': 'Background',
        # `codex update`는 Homebrew 설치본을 `brew upgrade --cask codex`로 올린다.
        'EnvironmentVariables': {'PATH': '/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin'},
        'StandardOutPath': str(LOG_FILE), 'StandardErrorPath': str(LOG_FILE)})
    domain = f'gui/{os.getuid()}'
    if destination.exists() and destination.read_bytes() == data:
        status = subprocess.run(['/bin/launchctl', 'print', f'{domain}/{LABEL}'],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)
        if status.returncode == 0:
            return
    destination.write_bytes(data)
    subprocess.run(['/bin/launchctl', 'bootout', f'{domain}/{LABEL}'], capture_output=True, timeout=10)
    subprocess.run(['/bin/launchctl', 'bootstrap', domain, str(destination)], check=True, timeout=10)


if __name__ == '__main__':
    install_service()
