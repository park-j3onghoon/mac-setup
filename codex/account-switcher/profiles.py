"""Keep each original managed login separate; supply runtime tokens in memory."""

import base64
from contextlib import contextmanager
from dataclasses import dataclass
import json
import math
import os
from pathlib import Path
import stat
import threading
import time

from base import BINARY
from policy import (DEFAULT_POLICY, DEFAULT_POLICY_NAME, DEFAULT_THRESHOLD, SHORTEST_POLL, UsageUnavailable,
                    subscribed_profiles)
from rpc import Rpc, RpcRejected
from state import RUNTIME, load, lock_before, read_checkpoint, save, snapshot
from switchcore import subscriptions
from switchcore.choices import pick
from switchcore.policy import POLICIES, SwitchPolicy


DEFAULT_HOMES = {"company": Path.home() / ".codex-work",
                 "personal": Path.home() / ".codex"}
# A computer's own values live outside git; the launcher runs through a ~/.local/bin link.
SETTINGS_FILE = Path(__file__).resolve().parents[2] / "private/codex/account-switcher/config.json"
SETTING_KEYS = ("homes", "threshold", "policy")
# refresh token은 한 번만 쓰인다. 답하지 않은 서버는 이미 회전된 토큰을 auth.json에 쓰기 전일 수
# 있으므로, macOS TCP 연결 제한(net.inet.tcp.keepinit 75초)보다 길게 답이나 새 로그인을 기다린 뒤 내린다.
ANSWER_GRACE = 90
RESTART_DELAY = 30


@dataclass(frozen=True)
class Settings:
    homes: dict[str, Path]
    threshold: float
    policy: SwitchPolicy

    @property
    def subscribed_homes(self):
        return {name: self.homes[name] for name in subscribed_profiles() if name in self.homes}

    @property
    def server_config(self):
        """The automatic server opens with the company setup (MCP servers, model)."""
        return self.homes["company"] / "config.toml"


DEFAULT_SETTINGS = Settings(DEFAULT_HOMES, DEFAULT_THRESHOLD, DEFAULT_POLICY)


def load_settings(path=None):
    """This computer's SETTINGS_FILE, or the built-in settings without one. UsageUnavailable tells
    which value to fix; the file picks the homes whose tokens the switcher reads."""
    path = SETTINGS_FILE if path is None else Path(path)
    if not path.exists() and not path.is_symlink():
        return DEFAULT_SETTINGS
    for item in (path.parent, path):
        info = item.lstat()
        if stat.S_ISLNK(info.st_mode) or info.st_uid != os.getuid():
            raise UsageUnavailable(f"Switcher settings must be your own file, not a link: {item}")
    path.parent.chmod(0o700)
    try:
        value = json.loads(path.read_text())
    except (OSError, ValueError) as error:
        raise UsageUnavailable(f"Cannot read switcher settings: {path}") from error
    if not isinstance(value, dict) or set(value) - set(SETTING_KEYS):
        raise UsageUnavailable(f"Invalid switcher settings: {path} (keys: {', '.join(SETTING_KEYS)})")
    homes = dict(DEFAULT_HOMES)
    folders = value.get("homes", {})
    if not isinstance(folders, dict) or set(folders) - set(homes):
        raise UsageUnavailable("Invalid switcher setting: homes (keys: company, personal)")
    for name, folder in folders.items():
        if not isinstance(folder, str) or "/" in folder or folder in ("", ".", "..", RUNTIME.name):
            raise UsageUnavailable(f"Invalid switcher setting: homes.{name}={folder} "
                                   "(one folder name directly under your home)")
        homes[name] = Path.home() / folder
    if homes["company"] == homes["personal"]:
        raise UsageUnavailable("Invalid switcher setting: homes (company and personal must differ)")
    threshold = value.get("threshold", DEFAULT_THRESHOLD)
    if (isinstance(threshold, bool) or not isinstance(threshold, (int, float))
            or not math.isfinite(threshold) or not 1 <= threshold <= 100):
        raise UsageUnavailable("Invalid switcher setting: threshold (a number from 1 to 100)")
    try:
        policy = pick("policy", value.get("policy", DEFAULT_POLICY_NAME), POLICIES)(threshold, SHORTEST_POLL)
    except ValueError as error:
        raise UsageUnavailable(str(error)) from error
    return Settings(homes, threshold, policy)


def credentials(home):
    try:
        data = json.loads((Path(home) / "auth.json").read_text())
        token = data["tokens"]["access_token"]
        claims = json.loads(base64.urlsafe_b64decode(token.split(".")[1] + "==="))
        auth = claims["https://api.openai.com/auth"]
        account, expires = auth["chatgpt_account_id"], claims["exp"]
        if (not isinstance(account, str) or not account.strip() or isinstance(expires, bool)
                or not isinstance(expires, (float, int)) or not math.isfinite(expires)):
            raise ValueError('Invalid saved workspace or token lifetime')
        # The plan type is optional in login and refresh replies (0.172.0); Codex then derives it.
        return {"accessToken": token, "chatgptAccountId": account,
                "chatgptPlanType": auth.get("chatgpt_plan_type"), "expires": expires}
    except (OSError, ValueError, KeyError, IndexError, TypeError, AttributeError) as error:
        raise LoginUnreadable("Saved ChatGPT login cannot be read") from error


def usage_account(result, read_account):
    # Codex 0.172.0 fills account/rateLimits/read's accountId only "when supplied by the backend";
    # account/read on the same connection names the same login in workspaceRouting.chatgptAccountId.
    if result.get('accountId') is not None:
        return result['accountId']
    return (read_account().get('workspaceRouting') or {}).get('chatgptAccountId')


def observe_plan(name, home, account_id, *readings):
    """Use local login claims until a newer quota response identifies the same workspace."""
    plan = None
    try:
        saved_at = (home / 'auth.json').stat().st_mtime
        login = credentials(home)
    except (OSError, LoginUnreadable):
        pass
    else:
        workspace = login['chatgptAccountId']
        if login['expires'] > time.time() and account_id in (None, workspace):
            plan = login['chatgptPlanType']
            for reading in readings:
                if (reading.get('account_id') == workspace and reading.get('observed_at', 0) >= saved_at
                        and isinstance(reading.get('plan_type'), str)):
                    saved_at, plan = reading['observed_at'], reading['plan_type']
    subscriptions.record_plan(f'codex.{name}', plan if isinstance(plan, str) else None)


def saved_token(home):
    try:
        return credentials(home)['accessToken']
    except UsageUnavailable:
        return None


class LoginUnreadable(UsageUnavailable):
    pass


class LoginExpired(UsageUnavailable):
    pass


class RefreshUnconfirmed(UsageUnavailable):
    pass


class RegistrationMismatch(UsageUnavailable):
    pass


def registered_accounts(homes, runtime_dir, previous_state=None, *, registration=None, deadline=None, persist=True):
    directory = Path(runtime_dir)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = directory / 'profile-bindings.json'
    with (directory / 'profile-bindings.lock').open('a') as lock:
        lock_before(lock, time.monotonic() + 20 if deadline is None else deadline)
        try:
            bindings = read_checkpoint(path)
            if not all(isinstance(value, str) and value for value in bindings.values()):
                raise UsageUnavailable(f'Invalid saved workspace registration: {path}')
        except UsageUnavailable as error:
            cause = error.__cause__
            if isinstance(cause, OSError) and not isinstance(cause, PermissionError):
                raise
            # A file emptied, cut short or locked by a restore or an edit is set aside, then rebuilt below
            # from the saved logins and accepted registration requests like a first run.
            if persist:
                os.replace(path, path.with_name(path.name + '.unreadable'))
            bindings = {}
        original = dict(bindings)
        if registration is not None:
            name, expected = registration
            if credentials(homes[name])['chatgptAccountId'] != expected:
                raise RegistrationMismatch('Saved workspace changed after registration was requested')
            bindings[name] = expected
        for name, home in homes.items():
            if name in bindings:
                continue
            if previous_state is None:
                previous_state = load(directory / 'account-switcher.json')
            previous = load(directory / f'profile-registration-{name}.json')
            if not previous:
                previous = load(directory / 'profile-registration.json')
            registered = previous_state.get('registration_requests', {}).get(name)
            if registered is None and not previous_state.get('registration_error'):
                registered = previous_state.get('registration_at')
            if (previous.get('profile') == name and previous.get('account_id')
                    and previous.get('requested_at') is not None
                    and previous.get('requested_at') == registered
                    and name not in previous_state.get('registration_errors', {})):
                bindings[name] = previous['account_id']
            else:
                try:
                    bindings[name] = credentials(home)['chatgptAccountId']
                except UsageUnavailable:
                    continue
        if persist and bindings != original:
            save(bindings, path, durable=True)
        return bindings


class Profile:
    def __init__(self, name, home, binary=BINARY, *, bindings_dir=None, account_id=None):
        self.name, self.home, self.binary = name, home, binary
        self.bindings_dir = bindings_dir
        self.account_id = account_id
        if bindings_dir is None:
            try:
                self.account_id = credentials(home)["chatgptAccountId"]
            except UsageUnavailable:
                pass
        self.client = None
        self.lock = threading.Lock()
        self.refresh_generation = 0
        self.failed_refresh = None
        self.unanswered = None
        self.restart_at = 0

    def observe_plan(self, *readings):
        observe_plan(self.name, self.home, self.account_id, *readings)

    def _connect(self, cancel=None):
        now = time.monotonic()
        if self.client is not None and self.client.closed:
            self._disconnect()
            self.restart_at = now + RESTART_DELAY
        if self.unanswered is not None:
            if self._may_be_saving():
                raise UsageUnavailable(f'The {self.name} login server has not answered; '
                                       'it may still be saving a refreshed login')
            if saved_token(self.home) == self.unanswered[1]:
                self._disconnect()
            self.unanswered = None
        if self.client is None:
            if now < self.restart_at:
                raise UsageUnavailable(f'The {self.name} login server stopped; it starts again shortly')
            try:
                self.client = (Rpc(self.binary, self.home, cancel=cancel) if cancel is not None
                               else Rpc(self.binary, self.home))
            except (OSError, UsageUnavailable):
                self.restart_at = time.monotonic() + RESTART_DELAY
                raise
        return self.client

    def _may_be_saving(self):
        """요청에 답하지 않은 이 서버가 회전된 refresh token을 아직 저장하지 않았고 유예도 남았다."""
        if self.unanswered is None or self.client is None:
            return False
        deadline, token = self.unanswered
        return time.monotonic() < deadline and saved_token(self.home) == token

    def _settle(self, client, error, token):
        """서버가 답한 오류는 연결을 유지하고, 답이 없으면 그 서버가 갱신 중일 수 있어 내리지 않고 기다린다."""
        if not client.closed and not isinstance(error, RpcRejected):
            self.unanswered = (time.monotonic() + ANSWER_GRACE, token)

    def register(self, expected):
        with self.lock:
            current = credentials(self.home)['chatgptAccountId']
            if current != expected:
                raise RegistrationMismatch('Saved workspace changed after registration was requested')
            if self.bindings_dir is not None:
                registered_accounts({self.name: self.home}, self.bindings_dir,
                                    registration=(self.name, current))
            if not self._may_be_saving():
                self._disconnect()
            self.account_id = current
            self.failed_refresh = None

    @contextmanager
    def token_lock(self, cancel):
        if cancel is None:
            with self.lock:
                yield
            return
        while not cancel.is_set():
            if self.lock.acquire(timeout=.1):
                try:
                    if cancel.is_set():
                        raise UsageUnavailable('Refresh cancelled')
                    yield
                finally:
                    self.lock.release()
                return
        raise UsageUnavailable('Refresh cancelled')

    def tokens(self, force=False, *, cancel=None):
        generation = self.refresh_generation
        with self.token_lock(cancel):
            if self.name not in subscribed_profiles():
                raise UsageUnavailable(f"The {self.name} profile is not subscribed")
            value = credentials(self.home)
            if self.account_id is None:
                self.account_id = (value['chatgptAccountId'] if self.bindings_dir is None else
                                   registered_accounts({self.name: self.home}, self.bindings_dir).get(self.name))
            if value["chatgptAccountId"] != self.account_id:
                raise RegistrationMismatch(f"The saved {self.name} workspace changed")
            original = value['accessToken']
            backing_off = (self.failed_refresh and self.failed_refresh[0] == original
                           and time.monotonic() < self.failed_refresh[1])
            if backing_off and self.failed_refresh[2] and not force and value['expires'] <= time.time():
                raise LoginExpired(f"The saved {self.name} login has expired")
            refresh = (generation == self.refresh_generation if force else
                       value['expires'] < time.time() + 300 and (not backing_off or value['expires'] <= time.time()))
            if refresh:
                client = None
                try:
                    client = self._connect(cancel)
                    if cancel is None:
                        client.request("account/read", {"refreshToken": True}, timeout=8)
                    else:
                        client.request("account/read", {"refreshToken": True}, timeout=8, cancel=cancel)
                except (OSError, UsageUnavailable) as error:
                    if client is not None:
                        self._settle(client, error, original)
                    if cancel is not None and cancel.is_set():
                        raise
                    value = credentials(self.home)
                    if isinstance(error, RpcRejected) and value['expires'] <= time.time():
                        raise LoginExpired(f"The saved {self.name} login was refused a refresh") from error
                    if force or value['expires'] <= time.time():
                        raise
                    self.failed_refresh = (original, time.monotonic() + 60, False)
                else:
                    value = credentials(self.home)
                    if force and value['accessToken'] == original:
                        raise RefreshUnconfirmed('Forced refresh returned the rejected credential')
                    self.failed_refresh = None
                if value['expires'] <= time.time():
                    self.failed_refresh = (value['accessToken'], time.monotonic() + 60, True)
                    raise LoginExpired(f"The saved {self.name} login is still expired after refresh")
            if value["chatgptAccountId"] != self.account_id:
                raise RegistrationMismatch(f"The saved {self.name} workspace changed")
            if refresh and value['accessToken'] != original:
                self.refresh_generation += 1
            value.pop("expires")
            return value

    def usage(self):
        token = self.tokens()['accessToken']
        with self.lock:
            client, account_id = self._connect(), self.account_id
        try:
            result = client.request("account/rateLimits/read", timeout=20)
            owner = usage_account(result, lambda: client.request("account/read", {"refreshToken": False}, timeout=20))
        except (OSError, UsageUnavailable) as error:
            with self.lock:
                if self.client is client:
                    self._settle(client, error, token)
            raise
        with self.lock:
            if self.client is not client or self.account_id != account_id or owner != account_id:
                if self.client is client:
                    self._disconnect()
                raise RegistrationMismatch(f"The {self.name} usage belongs to another workspace")
        return snapshot(dict(result, accountId=owner))

    def release(self):
        """서버를 끄되, 응답 없던 갱신을 아직 저장 중일 수 있으면 다음 release나 _connect가 끄도록 남겨 둔다."""
        with self.lock:
            if not self._may_be_saving():
                self._disconnect()

    def close(self):
        """서버를 끈다. 응답 없던 갱신을 저장 중일 수 있으면 새 로그인이 저장되거나 남은 유예가 지날 때까지 기다린다."""
        while True:
            with self.lock:
                if not self._may_be_saving():
                    self._disconnect()
                    return
            time.sleep(.5)

    def _disconnect(self):
        self.unanswered = None
        client, self.client = self.client, None
        if client:
            client.close()
