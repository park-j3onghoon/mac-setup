"""Whether the Mac is fully awake, so a switcher can leave network work out of a dark wake."""

import subprocess


def system_awake(runner=subprocess.run, *, unknown=True):
    """False in a dark wake: a lid-closed maintenance wake runs without graphics."""
    try:
        result = runner(['/usr/bin/pmset', '-g', 'systemstate'], capture_output=True, text=True,
                        timeout=5, check=False)
    except (OSError, subprocess.SubprocessError):
        return unknown
    prefix = 'Current System Capabilities are:'
    for line in result.stdout.splitlines() if result.returncode == 0 else ():
        if line.strip().startswith(prefix):
            capabilities = line.split(':', 1)[1].split()
            return 'Graphics' in capabilities if capabilities else unknown
    return unknown
