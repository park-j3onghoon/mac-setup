"""launchd가 하루에 한 번 `launcher.py update`로 Codex와 Claude 업데이트를 시도하게 등록한다. 설치 방법은 README.md에 있다."""
import os
import plistlib
import subprocess
import sys
from pathlib import Path

LABEL = 'local.ai-cli-update'
# 이 시각에 잠들어 있었으면 launchd가 깨어날 때 한 번 실행한다.
DAILY_AT = {'Hour': 6, 'Minute': 17}
LOG_FILE = Path.home() / 'Library/Logs/ai-cli-update.log'


def install_service():
    destination = Path.home() / f'Library/LaunchAgents/{LABEL}.plist'
    destination.write_bytes(plistlib.dumps({
        'Label': LABEL,
        # 내려받는 동안 유휴 잠자기로 멈추지 않게 한다.
        'ProgramArguments': ['/usr/bin/caffeinate', '-i', sys.executable,
                             str(Path(__file__).with_name('launcher.py').resolve()), 'update'],
        'StartCalendarInterval': DAILY_AT, 'ProcessType': 'Background',
        # `codex update`는 brew를 부르고, `claude update`는 ~/.local/bin이 PATH에 없으면 경고한다.
        'EnvironmentVariables': {
            'PATH': f'{Path.home()}/.local/bin:/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin'},
        'StandardOutPath': str(LOG_FILE), 'StandardErrorPath': str(LOG_FILE)}))
    domain = f'gui/{os.getuid()}'
    subprocess.run(['/bin/launchctl', 'bootout', f'{domain}/{LABEL}'], capture_output=True, timeout=10)
    subprocess.run(['/bin/launchctl', 'bootstrap', domain, str(destination)], check=True, timeout=10)


if __name__ == '__main__':
    install_service()
