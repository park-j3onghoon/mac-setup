"""쓰는 앱은 그대로 두고 패키지 이름만 다른 사본을 옆에 깔아 접근성 서비스를 하나씩 켠다.

기기 일련번호와 앱 데이터 내용은 출력하지 않는다. 쓰는 앱이 debuggable이면 앱 데이터는 폰 안에서만 사본으로 옮기고,
되돌린 뒤 견줄 백업만 산출물 폴더에 둔다. 쓰는 앱이 debuggable이 아니면(Play 배포판) 데이터를 읽지 못하므로 백업과
데이터 해시 비교 대신 버전과 설치 시각으로 전후를 견주고, 사본에는 --settings로 준 파일만 넣는다.
"""
import argparse
import hashlib
import json
import re
import shlex
import shutil
import subprocess
import time
from pathlib import Path, PurePosixPath

COPY_NAME = re.compile(r'[a-z][a-z0-9]*')
USER_APP = 'app'
BOUND_WAIT_SECONDS = 15
DISCONNECTED = re.compile(rb"device '[^']*' not found|device offline|no devices/emulators found")
ADB = []


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--folder', type=Path, required=True, help='phone.json과 백업을 두는 산출물 폴더')
    commands = parser.add_subparsers(dest='command', required=True)
    begin = commands.add_parser('begin', help='테스트 전 폰 상태와 쓰는 앱 데이터의 백업을 남긴다')
    begin.add_argument('--sdk', type=Path, required=True, help='platform-tools와 build-tools가 있는 Android SDK 폴더')
    begin.add_argument('--app', required=True, help='쓰는 앱의 패키지 이름')
    begin.add_argument('--service', required=True, help='접근성 서비스 클래스의 전체 이름')
    begin.add_argument('--data', action='append', required=True, help='사본으로 옮길 데이터 파일(앱 폴더 기준 경로)')
    begin.add_argument('--model', help='연결된 폰의 ro.product.model이 이 값이 아니면 멈춘다')
    install = commands.add_parser('install', help='사본을 깔거나 이미 깔린 같은 빌드를 두고 쓰는 앱 데이터를 옮긴다')
    install.add_argument('name')
    install.add_argument('apk', type=Path)
    install.add_argument('--settings', type=Path, action='append', default=[],
                         help='쓰는 앱이 debuggable이 아닐 때 사본에 넣을 파일(이름이 --data 파일 이름과 같아야 한다)')
    use = commands.add_parser('use', help=f'사본 하나나 쓰는 앱({USER_APP})의 접근성 서비스만 켠다')
    use.add_argument('name')
    remove = commands.add_parser('remove', help='--keep에 없는 사본을 지운다')
    remove.add_argument('--keep', nargs='*', action='extend', default=[])
    remove.add_argument('names', nargs='*', help=argparse.SUPPRESS)
    commands.add_parser('end', help='테스트 전 상태로 되돌리고 같은지 확인한다')
    commands.add_parser('status', help='쓰는 앱과 사본의 버전, 켜짐과 실행 여부를 보인다')
    arguments = parser.parse_args()
    if arguments.command == 'remove' and arguments.names:
        raise SystemExit('remove takes no copy names: ' + ' '.join(arguments.names)
                         + '; pass the copies to keep as --keep NAME ..., or run remove with no arguments'
                         + ' to remove every copy')
    if arguments.command == 'begin':
        begin_test(arguments.folder, {'sdk': str(arguments.sdk), 'app': arguments.app, 'service': arguments.service,
                                      'data': arguments.data, 'model': arguments.model})
        return
    state = load_state(arguments.folder)
    connect(state)
    {
        'install': lambda: install_copy(state, arguments.name, arguments.apk, arguments.settings),
        'use': lambda: use_app(state, arguments.name),
        'remove': lambda: (remove_copies(state, arguments.keep), write_state(arguments.folder, state)),
        'end': lambda: end_test(arguments.folder, state),
        'status': lambda: print(json.dumps(read_status(state), ensure_ascii=False, indent=1), flush=True),
    }[arguments.command]()


def begin_test(folder, config):
    state_path = folder / 'phone.json'
    if state_path.exists() and not json.loads(state_path.read_text())['ended']:
        raise SystemExit(f'A test in {folder} has not ended; run end first')
    connect(config)
    config = {**config, 'debuggable': is_debuggable(config['app'])}
    data = read_app_data(config)
    backup = folder / 'device-backup'
    backup.mkdir(parents=True, exist_ok=True)
    backup.chmod(0o700)
    for path, content in data.items():
        if hashlib.sha256(content).hexdigest() != read_data_sha256(config['app'], path):
            raise SystemExit(f'The backup of {path} differs from the phone; check that run-as works for the app')
        target = backup / PurePosixPath(path).name
        target.write_bytes(content)
        target.chmod(0o600)
    state = {**config, 'before': read_phone_state(config, data), 'ended': False, 'kept': [],
             'copies_before': sorted(read_copy_packages(config))}
    write_state(folder, state)
    if not config['debuggable']:
        print(f"{config['app']} is not debuggable: no data backup; compared by version and install times", flush=True)
    print(json.dumps(read_status(state), ensure_ascii=False, indent=1), flush=True)


def load_state(folder):
    state_path = folder / 'phone.json'
    if not state_path.exists():
        raise SystemExit(f'{state_path} is missing; run begin first')
    state = json.loads(state_path.read_text())
    if state['ended']:
        raise SystemExit(f'The test in {folder} has ended; run begin with a new --folder')
    return state


def write_state(folder, state):
    (folder / 'phone.json').write_text(json.dumps(state, ensure_ascii=False, indent=1) + '\n')


def install_copy(state, name, apk, settings):
    package = copy_package(state, name)
    files = settings_files(state, settings)
    found = read_apk_package(state, apk)
    if found != package:
        raise SystemExit(f'APK package is {found}; build the copy with applicationId {package}')
    if package in active_packages(state, read_setting('enabled_accessibility_services')):
        raise SystemExit(f'{package} is turned on; run use {USER_APP} before installing it again')
    installed = package in read_installed_packages()
    if installed and read_installed_apk_sha256(package) != hashlib.sha256(apk.read_bytes()).hexdigest():
        raise SystemExit(f'{package} is installed from another build; remove it or give this build another name')
    if installed:
        # 앞서 켜졌던 사본은 데이터를 메모리에 들고 있다가 옮긴 파일 위에 다시 쓸 수 있다.
        shell('am force-stop ' + package)
    else:
        adb('install', str(apk), timeout=300)
    if state['debuggable']:
        copy_app_data(state, package)
    else:
        write_given_settings(state, package, files)
    print(json.dumps({'ready': package, 'version': read_version(package)}, ensure_ascii=False), flush=True)


def copy_app_data(state, package):
    for path in state['data']:
        shell(f'run-as {package} mkdir -p {shlex.quote(str(PurePosixPath(path).parent))}')
        write = shlex.quote('cat > ' + shlex.quote(path))
        shell(f"run-as {state['app']} cat {shlex.quote(path)} | run-as {package} sh -c {write}")
        if read_data_sha256(package, path) != read_data_sha256(state['app'], path):
            raise SystemExit(f'App data was not copied: package={package} file={path}; '
                             'both builds must be debuggable for run-as')


def settings_files(state, settings):
    """--data 파일 이름으로 모은 로컬 파일. 쓰는 앱이 debuggable이면 앱 데이터를 옮기므로 받지 않는다."""
    files = {path.name: path for path in settings}
    wanted = {PurePosixPath(path).name for path in state['data']}
    if files and state['debuggable']:
        raise SystemExit(f"{state['app']} is debuggable; its data is copied, so --settings is not accepted")
    if set(files) - wanted:
        raise SystemExit('--settings file names must be one of: ' + ', '.join(sorted(wanted)))
    return files


def write_given_settings(state, package, files):
    for path in state['data']:
        local = files.get(PurePosixPath(path).name)
        if local is None:
            print(f"not copied: {path}; {state['app']} is not debuggable, so {package} keeps its own settings",
                  flush=True)
            continue
        content = local.read_bytes()
        shell(f'run-as {package} mkdir -p {shlex.quote(str(PurePosixPath(path).parent))}')
        adb('shell', f'run-as {package} sh -c ' + shlex.quote('cat > ' + shlex.quote(path)), content=content)
        if read_data_sha256(package, path) != hashlib.sha256(content).hexdigest():
            raise SystemExit(f'Settings were not written: package={package} file={path}')
        print(f'written from {local.name}: {path}', flush=True)


def use_app(state, name):
    package = state['app'] if name == USER_APP else copy_package(state, name)
    if package not in read_installed_packages():
        raise SystemExit(f'{package} is not installed; run install {name} {{apk}} first')
    target = service_of(state, package)
    enabled = read_setting('enabled_accessibility_services')
    others = [service for service in split_services(enabled) if not is_app_or_copy(state, package_of(service))]
    write_services(':'.join([*others, target]))
    shell('settings put secure accessibility_enabled 1')
    wait_until_bound(target)
    print('turned on: ' + package, flush=True)


def remove_copies(state, keep):
    kept = {copy_package(state, name) for name in keep}
    in_use = (active_packages(state, state['before']['enabled_accessibility_services'])
              | active_packages(state, read_setting('enabled_accessibility_services')))
    removing = sorted(package for package in read_installed_packages()
                      if package.startswith(state['app'] + '.') and package not in kept)
    blocked = sorted(set(removing) & in_use)
    if blocked:
        raise SystemExit('These copies were turned on before or during the test: ' + ', '.join(blocked)
                         + '; ask the user before removing them, or pass them to --keep')
    for package in removing:
        adb('uninstall', package, timeout=120)
    state['kept'] = sorted(set(state.get('kept', [])) | kept)
    print(json.dumps({'removed': removing, 'kept': sorted(kept)}, ensure_ascii=False), flush=True)


def end_test(folder, state):
    left = sorted(read_copy_packages(state) - set(state.get('copies_before', [])) - set(state.get('kept', [])))
    if left:
        raise SystemExit('Copies installed during this test are still on the phone: ' + ', '.join(left)
                         + f'; run `copies.py --folder {folder} remove [--keep NAME ...]` first, then end'
                         ' (end cannot be followed by remove)')
    before = state['before']
    write_services(before['enabled_accessibility_services'])
    shell('settings put secure accessibility_enabled ' + before['accessibility_enabled'])
    for package in active_packages(state, before['enabled_accessibility_services']):
        wait_until_bound(service_of(state, package))
    after = read_phone_state(state, read_app_data(state))
    differing = sorted(key for key in before if after[key] != before[key])
    if differing:
        raise SystemExit('The phone differs from before the test: ' + ', '.join(differing)
                         + f'; the backup stays in {folder / "device-backup"}')
    shutil.rmtree(folder / 'device-backup')
    write_state(folder, {**state, 'ended': True})
    print('restored and verified: ' + ', '.join(before), flush=True)


def read_status(state):
    enabled = active_packages(state, read_setting('enabled_accessibility_services'))
    accessibility = shell('dumpsys accessibility')
    return {package: {'version': read_version(package), 'turned_on': package in enabled,
                      'running': is_bound(accessibility, service_of(state, package))}
            for package in sorted(read_installed_packages()) if is_app_or_copy(state, package)}


def read_phone_state(config, data):
    state = {
        'enabled_accessibility_services': read_setting('enabled_accessibility_services'),
        'accessibility_enabled': read_setting('accessibility_enabled'),
        'app_version_and_install_times': shell(
            f"dumpsys package {config['app']} | grep -E 'versionCode|versionName|firstInstallTime|lastUpdateTime'"),
    }
    # 읽지 못한 데이터의 해시는 넣지 않는다: 빈 값끼리 같다고 end가 "verified"로 내보내게 된다.
    if config['debuggable']:
        state['app_data_sha256'] = {path: hashlib.sha256(content).hexdigest() for path, content in data.items()}
    return state


def is_debuggable(package):
    return 'DEBUGGABLE' in shell(f'dumpsys package {package} | grep -m1 pkgFlags=')


def read_app_data(config):
    if not config['debuggable']:
        return {}
    return {path: adb('shell', f"run-as {config['app']} cat {shlex.quote(path)}") for path in config['data']}


def copy_package(state, name):
    if not COPY_NAME.fullmatch(name) or name == USER_APP:
        raise SystemExit(f'A copy name is lowercase letters and digits starting with a letter, other than {USER_APP}: '
                         f'got {name}')
    return f"{state['app']}.{name}"


def is_app_or_copy(state, package):
    return package == state['app'] or package.startswith(state['app'] + '.')


def active_packages(state, enabled):
    return {package_of(service) for service in split_services(enabled) if is_app_or_copy(state, package_of(service))}


def split_services(enabled):
    return [service for service in enabled.split(':') if service and service != 'null']


def package_of(service):
    return service.split('/')[0]


def service_of(state, package):
    return f"{package}/{state['service']}"


def write_services(services):
    if read_setting('enabled_accessibility_services') == services:
        return
    shell('settings put secure enabled_accessibility_services ' + shlex.quote(services))
    time.sleep(2)
    if read_setting('enabled_accessibility_services') != services:
        raise SystemExit('Accessibility services were not stored as written: ' + services)


def wait_until_bound(service):
    if poll_bound(service):
        return
    # Android는 강제 종료된 서비스를 죽은 것으로 적어 두고 목록에서 빠졌다 들어올 때까지 다시 붙이지 않는다.
    enabled = read_setting('enabled_accessibility_services')
    write_services(':'.join(name for name in split_services(enabled) if name != service))
    write_services(enabled)
    if not poll_bound(service):
        raise SystemExit(f'Accessibility service is not running: {service}; '
                         'open the app once, then run the same command again')


def poll_bound(service):
    for _ in range(BOUND_WAIT_SECONDS):
        if is_bound(shell('dumpsys accessibility'), service):
            return True
        time.sleep(1)
    return False


def is_bound(accessibility, service):
    bound = re.search(r'Bound services:\{(.*?)Enabled services:\{', accessibility, re.S)[1]
    package, name = service.split('/')
    shown = name[len(package):] if name.startswith(package + '.') else name
    return f'id={package}/{shown},' in bound


def read_setting(name):
    return shell('settings get secure ' + name)


def read_installed_packages():
    return {line.removeprefix('package:') for line in shell('pm list packages --user 0').split()}


def read_copy_packages(config):
    return {package for package in read_installed_packages() if package.startswith(config['app'] + '.')}


def read_installed_apk_sha256(package):
    apk = shell('pm path ' + package).splitlines()[0].removeprefix('package:')
    return shell('sha256sum ' + shlex.quote(apk)).split()[0]


def read_data_sha256(package, path):
    return shell(f'run-as {package} sha256sum {shlex.quote(path)}').split()[0]


def read_version(package):
    return shell(f'dumpsys package {package} | grep -m1 versionName').strip()


def read_apk_package(state, apk):
    tools = sorted((Path(state['sdk']) / 'build-tools').glob('*/aapt2'),
                   key=lambda path: [int(part) for part in re.findall(r'\d+', path.parent.name)])
    badging = subprocess.run([str(tools[-1]), 'dump', 'badging', str(apk)], capture_output=True, timeout=60,
                             check=True).stdout.decode()
    return re.search(r"package: name='([^']+)'", badging)[1]


def connect(config):
    adb_bin = str(Path(config['sdk']) / 'platform-tools' / 'adb')
    listed = subprocess.run([adb_bin, 'devices'], capture_output=True, timeout=20).stdout.decode()
    serials = [line.split()[0] for line in listed.splitlines()[1:] if line.split()[1:2] == ['device']]
    if len(serials) != 1:
        raise SystemExit(f'Expected exactly one connected phone, found {len(serials)}; connect only the test phone')
    ADB[:] = [adb_bin, '-s', serials[0]]
    if config['model'] and shell('getprop ro.product.model') != config['model']:
        raise SystemExit(f"The connected phone is not {config['model']}; "
                         'connect the phone named in the project settings')


def shell(command, timeout=30):
    return adb('shell', command, timeout=timeout).decode(errors='replace').strip()


def adb(*arguments, timeout=30, content=None):
    result = subprocess.run(ADB + list(arguments), capture_output=True, timeout=timeout, input=content)
    if result.returncode and DISCONNECTED.search(result.stderr):
        # 이 폰의 USB 연결은 몇 분마다 잠깐 끊긴다. 명령이 폰에 닿지 않은 경우만 한 번 다시 보낸다.
        print('adb reconnecting', flush=True)
        subprocess.run(ADB + ['wait-for-device'], capture_output=True, timeout=40)
        result = subprocess.run(ADB + list(arguments), capture_output=True, timeout=timeout, input=content)
    if result.returncode:
        raise SystemExit('adb failed: ' + (result.stderr or result.stdout).decode(errors='replace')[:300])
    return result.stdout


if __name__ == '__main__':
    main()
