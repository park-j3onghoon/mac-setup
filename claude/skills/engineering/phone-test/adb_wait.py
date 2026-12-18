"""폰이 adb에 `device`로 잡힐 때까지 기다리고, USB에 꽂힌 폰을 adb server가 놓쳤을 때만 server를 다시 띄운다.

오래 떠 있던 adb server는 다시 꽂은 폰의 adb 인터페이스를 잡지 못할 때가 있다. 그때 인터페이스는 USB 버스에 있고
잡은 프로세스(UsbExclusiveOwner)가 없다. USB 버스에 인터페이스가 없으면 사용자가 선을 뽑은 것이므로 server를
건드리지 않고 기다린다. 기기 일련번호는 출력하지 않는다. 잡히면 0, 시간이 지나면 상태를 적고 1로 끝난다.
"""
import argparse
import plistlib
import subprocess
import time
from pathlib import Path

POLL_SECONDS = 5
MISSED_POLLS = 2
ADB_INTERFACE = (255, 66)  # USB vendor-specific class, Android adb subclass
READY = 'phone ready'
MISSED = 'phone on USB but adb missed it'


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--sdk', type=Path, required=True, help='platform-tools가 있는 Android SDK 폴더')
    parser.add_argument('--timeout', type=float, default=3600, help='기다릴 최대 초')
    arguments = parser.parse_args()
    adb_bin = str(arguments.sdk / 'platform-tools' / 'adb')
    deadline = time.monotonic() + arguments.timeout
    missed_polls = 0
    while True:
        state = read_phone_state(adb_bin)
        if state == READY:
            print(READY, flush=True)
            return
        missed_polls = missed_polls + 1 if state == MISSED else 0
        if missed_polls == MISSED_POLLS:
            print(MISSED + ': restarting adb server', flush=True)
            restart_server(adb_bin)
            missed_polls = 0
        if time.monotonic() >= deadline:
            raise SystemExit('phone not ready: ' + state)
        time.sleep(POLL_SECONDS)


def read_phone_state(adb_bin):
    listed = subprocess.run([adb_bin, 'devices'], capture_output=True, text=True, timeout=20, check=True).stdout
    adb_states = [line.split('\t')[1] for line in listed.splitlines()[1:] if '\t' in line]
    if 'device' in adb_states:
        return READY
    if adb_states:
        return 'adb lists the phone as ' + adb_states[0]
    owners = [interface.get('UsbExclusiveOwner') for interface in read_adb_interfaces()]
    if not owners:
        return 'phone not on USB'
    if None in owners:
        return MISSED
    return 'phone on USB held by ' + owners[0]


def read_adb_interfaces():
    raw = subprocess.run(['ioreg', '-r', '-c', 'IOUSBHostInterface', '-a'], capture_output=True, timeout=20,
                         check=True).stdout
    # USB 장치가 하나도 없으면 ioreg는 빈 출력을 낸다.
    interfaces = plistlib.loads(raw) if raw else []
    return [interface for interface in interfaces
            if (interface.get('bInterfaceClass'), interface.get('bInterfaceSubClass')) == ADB_INTERFACE]


def restart_server(adb_bin):
    subprocess.run([adb_bin, 'kill-server'], capture_output=True, timeout=20, check=True)
    subprocess.run([adb_bin, 'start-server'], capture_output=True, timeout=30, check=True)


if __name__ == '__main__':
    main()
