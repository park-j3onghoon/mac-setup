"""Open an interactive sign-in in the dedicated Chrome profile."""
import argparse
import os
from pathlib import Path
import subprocess
from urllib.parse import urlsplit

from install import HEADLESS_PROFILE


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('url', help='HTTPS sign-in page for this task')
    url = parser.parse_args().url
    if urlsplit(url).scheme != 'https' or not urlsplit(url).hostname:
        parser.error('Provide an HTTPS sign-in URL.')
    HEADLESS_PROFILE.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        lock = os.readlink(HEADLESS_PROFILE / 'SingletonLock')
        pid = int(lock.rsplit('-', 1)[-1])
        os.kill(pid, 0)
    except (FileNotFoundError, ProcessLookupError):
        pass
    else:
        parser.exit(1, 'The dedicated Chrome profile is in use. Finish its browser tasks or close its sign-in window first.\n')
    chrome = Path('/Applications/Google Chrome.app/Contents/MacOS/Google Chrome')
    return subprocess.run([str(chrome), f'--user-data-dir={HEADLESS_PROFILE}', '--no-first-run',
                           '--no-default-browser-check', f'--app={url}']).returncode


if __name__ == '__main__':
    raise SystemExit(main())
