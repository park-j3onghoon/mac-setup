"""Enrollment, polling, and a recoverable swap of only Claude's account fields."""

from contextlib import contextmanager
from dataclasses import asdict, replace
import hashlib
import json
import math
from pathlib import Path
import re
import time

from api import ApiError, BackoffWait, model_family, unrecognized_windows, window_model
from compatibility import (CompatibilityStepFailed, IncompatibleLayout, binary_identity,
                           check as check_compatibility)
from macos import KeychainError, SavedCredentialError, system_awake
from refresh import DEFAULT_TERMINAL, LIMIT_REJECTIONS, record_switch
from storage import LockBusy, RetryLater, SwitcherError, email_key, fingerprint, read_json
from switchcore.choices import TERMINALS, pick
from switchcore.policy import LONGEST_POLL_SECONDS, POLICIES, Decision, PriorityPolicy, poll_interval
from switchcore.quota import Usage, Window
from switchcore.subscriptions import CLAUDE_ROLES, claude_accounts, claude_roles, record_plan
from weekly_policy import EarliestResetPolicy, PinnedAccountPolicy


DEFAULT_POLICY_NAME = 'priority'
# Wall-clock seconds a cycle may gain over time.monotonic before it counts as slept through: its
# readings then span the sleep, so the cycle decides nothing and polls again after waking.
SLEEP_GAP_SECONDS = 30
# Claude Code 2.1.333 keeps a refresh token's absolute expiry (refreshTokenExpiresAt, epoch ms) with the
# login; the account needs a new login before then, so the runtime names it this long ahead.
LOGIN_EXPIRY_NOTICE_SECONDS = 3 * 86400
CLAUDE_POLICIES = {**POLICIES, 'earliest-reset': EarliestResetPolicy}
RATE_LIMIT_QUIET_SECONDS = 600
EARLY_RESETS = 'early_resets'
# The pending-swap journal keeps each login it carries in its own vault item. A swap journal holds two
# logins, about 2.6 KB, which exceeds the 4032-character line `security -i` reads, and a longer item goes
# through the command's arguments, which any process of this user can list (ps).
JOURNAL = '__transaction__'
JOURNAL_PARTS = ('after', 'before', 'previous', 'restore', 'unexpected_account')
JOURNAL_ITEMS = (JOURNAL, *(f'{JOURNAL}.{part}' for part in JOURNAL_PARTS))


class EmptyLogin(SwitcherError):
    """Claude Code emptied the active login's access token after its refresh was refused."""


def matches_identity(account, actual):
    return (email_key(actual.get('email')) == email_key(account.get('emailAddress'))
            and actual.get('uuid') == account.get('accountUuid')
            and (account.get('organizationUuid') is None
                 or actual.get('organizationUuid') == account['organizationUuid']))


def oauth_generation(oauth):
    return hashlib.sha256(json.dumps(oauth, sort_keys=True).encode()).hexdigest()


def refresh_generation(bundle):
    token = bundle['oauth'].get('refreshToken')
    generation = hashlib.sha256(token.encode()).hexdigest() if isinstance(token, str) and token else None
    if generation and generation == bundle.get('rotation_pending'):
        raise ApiError('token refresh', 400, 0, 'rotation_uncertain')
    if generation and generation == bundle.get('rejected_refresh'):
        raise ApiError('token refresh', 400, 0, 'invalid_grant')
    return generation


def credential_plan(account, oauth):
    oauth = oauth if isinstance(oauth, dict) else {}
    for tier in (account.get('userRateLimitTier'), oauth.get('rateLimitTier'), account.get('organizationRateLimitTier')):
        if tier:
            return tier if isinstance(tier, str) and re.fullmatch(r'default_claude_[a-z0-9_]{1,40}', tier) else None
    for plan in (account.get('planDisplayName'), oauth.get('subscriptionType')):
        if isinstance(plan, str) and plan.lower() in ('free', 'pro', 'max', 'ultra', 'team', 'enterprise'):
            return plan.lower()
    return None


def validate_config(config):
    required = ('primary', 'fallback', 'config_home', 'config_path',
                'claude_executable', 'supported_version')
    if any(not isinstance(config.get(k), str) or not config[k] for k in required):
        raise SwitcherError('Run init to create a complete configuration')
    emails = [config[role] for role in CLAUDE_ROLES if role in config]
    for email in emails:
        if not isinstance(email, str) or '@' not in email or any(c.isspace() for c in email):
            raise SwitcherError('Invalid configured account email')
    if len({email_key(email) for email in emails}) != len(emails):
        raise SwitcherError('Every configured role must be a different account')
    for key, low, high in (('threshold', 1, 100), ('poll_seconds', 30, 300),
                           ('settle_seconds', 45, 300)):
        value = config.get(key)
        if (isinstance(value, bool) or not isinstance(value, (int, float))
                or not math.isfinite(value) or not low <= value <= high):
            raise SwitcherError(f'Invalid switcher setting: {key}')
    try:
        pick('policy', config.get('policy', DEFAULT_POLICY_NAME), CLAUDE_POLICIES)
    except ValueError as error:
        raise SwitcherError(str(error)) from error


def config_warnings(config):
    """Problems in settings only the turn-end hook reads: they stop the hook (config_error:terminal in
    session-restarts.log), never the service."""
    try:
        pick('terminal', config.get('terminal', DEFAULT_TERMINAL), TERMINALS)
    except ValueError as error:
        return [str(error)]
    return []


def backoff_deadline(account_limits, operation, now):
    """The stored Retry-After deadline of an operation; 0 when now is before the request that set it,
    which only a clock set back can cause."""
    since = account_limits.get(operation + '_since')
    return 0 if since is not None and now < since else account_limits.get(operation, 0)


def request_pending(preference, runtime):
    """Whether a dashboard switch request (immediate) has not been carried out yet."""
    return (preference.get('immediate') is True
            and preference.get('requested_at') != runtime.get('preference_at'))


def rate_limit_streak(limits, operation, now):
    """Server 429 answers in a row for one account's operation; ten quiet minutes forgive one. A streak
    recorded after now (the clock went back) counts as none, as backoff_deadline drops such a deadline."""
    at = limits.get(operation + '_429_at', now)
    if now < at:
        return 0
    return max(0, limits.get(operation + '_429s', 0) - int((now - at) // RATE_LIMIT_QUIET_SECONDS))


def saved_usage(value):
    """The last reading runtime.json keeps for an account, stale or not; None before the first."""
    if not value:
        return None
    return Usage(value.get('checked_at', 0), tuple(
        Window(w.get('name', ''), w.get('percent'), w.get('resets_at'), w.get('blocked', False),
               w.get('binding', True))
        for w in value.get('windows', [])))


def same_window(window, name, resets_at):
    """Whether window is the one called name that resets at resets_at; the usage API gives the same reset a
    fraction of a second apart between answers."""
    return window.name == name and window.resets_at is not None and abs(window.resets_at - resets_at) < 60


class Switcher:
    def __init__(self, config, state, live, vault, api):
        validate_config(config)
        self.config, self.state, self.live = config, state, live
        self.vault, self.api = vault, api
        self.accounts = tuple(claude_roles(config))
        self.policy = pick('policy', config.get('policy', DEFAULT_POLICY_NAME), CLAUDE_POLICIES)(
            config['threshold'], config['poll_seconds'])
        self.pinned_policy = PinnedAccountPolicy(config['threshold'], config['poll_seconds'])
        # Moving off an account at 100% or locked admits any reading below 100% (active_blocked).
        self.unblocked_policy = PriorityPolicy(100, config['poll_seconds'])

        self._last_preference = None
        self.rejected_preference = None
        self.compatibility_failure = None

    def account_key(self, email):
        return next((e for e in self.accounts if email_key(email) == email_key(e)), email)

    @property
    def subscribed_accounts(self):
        return tuple(claude_accounts(self.config))

    def observe_subscription_plans(self, snapshot=None):
        """Inspect enrollment metadata without a prompt or an API call, including logins excluded by price."""
        roles = claude_roles(self.config)
        roster = self.state.load('roster')
        if snapshot is None:
            blob, account = None, None
            try:
                with self.live.locked():
                    raw = self.live.config.read_bytes()
                    try:
                        blob = self.vault.read_active_for_measurement()
                    except (KeychainError, ValueError):
                        pass
                account = self.live.account(raw)
            except (LockBusy, RetryLater):
                raise
            except (OSError, ValueError, SwitcherError):
                pass
        else:
            blob, account = snapshot
        active = self.account_key(account.get('emailAddress')) if isinstance(account, dict) else None
        for email, role in roles.items():
            bundle = None
            if active and roster.get(email, {}).get('registered'):
                if email == active:
                    bundle = {'account': account, 'oauth': blob.get('claudeAiOauth') if isinstance(blob, dict) else {}}
                else:
                    try:
                        bundle = self.vault.read_saved_for_measurement(email)
                    except (KeychainError, ValueError):
                        pass
            plan = None
            if isinstance(bundle, dict) and isinstance(bundle.get('account'), dict):
                if self.account_key(bundle['account'].get('emailAddress')) == email:
                    plan = credential_plan(bundle['account'], bundle.get('oauth'))
            record_plan(role, plan)

    def valid_preference(self, value):
        return isinstance(value, dict) and (not value or
            ('preferred' in value and self.account_key(value['preferred']) in (*self.subscribed_accounts, None)))

    def preference(self):
        """The dashboard's last valid request; {} is the automatic rule. A request naming an account outside
        the roster stays in rejected_preference while the previous request goes on."""
        try:
            value = self.state.load('preference')
        except (OSError, ValueError, SwitcherError):
            value = None  # the dashboard is replacing the file
        if self.valid_preference(value):
            self._last_preference, self.rejected_preference = value, None
            return value
        if isinstance(value, dict):
            self.rejected_preference = value
        if not self.valid_preference(self._last_preference):
            saved = self.state.load('runtime').get('last_preference')
            self._last_preference = saved if self.valid_preference(saved) else None
        if self._last_preference is not None:
            return self._last_preference
        if self.rejected_preference is not None:
            return {}
        raise SwitcherError('Account preference is temporarily unreadable')

    def request_metadata(self, email, operation, now, call, *args):
        now = time.time() if now is None else now
        limits = self.state.load('api_backoff').get(email, {})
        deadline = backoff_deadline(limits, operation, now)
        if deadline > now:
            raise BackoffWait(operation, 429, deadline - now)
        # Wall-clock time, unlike time.monotonic, also counts a sleep before the answer arrived.
        started = time.time()
        try:
            result = call(*args)
        except ApiError as exc:
            if exc.retry_after and exc.status != 401:
                deadline = now + (time.time() - started) + exc.retry_after
                with self.state.lock('api-backoff', blocking=True):
                    limits = self.state.load('api_backoff')
                    account_limits = limits.setdefault(email, {})
                    if exc.status == 429:
                        streak = rate_limit_streak(account_limits, operation, now) + 1
                        account_limits.update({operation + '_429s': streak, operation + '_429_at': now})
                        deadline = max(deadline, now + self.rate_limit_spacing(streak))
                    if deadline > backoff_deadline(account_limits, operation, now):
                        account_limits.update({operation: deadline, operation + '_since': now})
                    self.state.save('api_backoff', limits)
            raise
        if operation + '_429s' in limits:
            with self.state.lock('api-backoff', blocking=True):
                limits = self.state.load('api_backoff')
                account_limits = limits.setdefault(email, {})
                streak = rate_limit_streak(account_limits, operation, now)
                if streak:
                    account_limits.update({operation: now + self.rate_limit_spacing(streak), operation + '_since': now})
                else:
                    for key in (operation + '_429s', operation + '_429_at'):
                        account_limits.pop(key, None)
                self.state.save('api_backoff', limits)
        return result

    def rate_limit_spacing(self, streak):
        """60 s polls of one token alternated 200 and 429 (2026-11-30: 104 of 210 reads), while reads
        120 s apart passed. Each 429 in a row doubles the spacing: 120, 240, 480 s, then the longest poll."""
        return min(LONGEST_POLL_SECONDS, self.config['poll_seconds'] * 2 ** streak)

    def read_usage(self, email, oauth, clock):
        """A reading dated when its answer arrived, so a sleep during the request does not age it. A limit on
        one model binds only while Claude Code's default model is that model or names no single model."""
        settings = Path(self.config['config_home']) / 'settings.json'
        default = model_family(read_json(settings).get('model')) if settings.is_file() else None
        started = clock()
        reading = self.request_metadata(email, 'usage', started, self.api.usage, oauth, started)
        windows = tuple(replace(w, binding=default is None or window_model(w.name) in (None, default))
                        for w in reading.windows)
        return self.with_limit_rejections(email, replace(reading, checked_at=clock(), windows=windows))

    def with_limit_rejections(self, email, reading):
        """The reading with each window a limit error named (refresh.record_limit_rejections) blocked, whatever
        percentage it reports. Usage only grows until a reset, so a lower percentage than the last reading of the
        same window means the provider reset it early, which leaves its reset time as it was (2026-12-24: a
        weekly limit refused requests at 02:55 and had room again at 13:19); errors before that no longer count."""
        previous = saved_usage(self.state.load('runtime').get('usage', {}).get(email))
        for before in previous.windows if previous else ():
            if before.percent is not None and before.resets_at is not None and any(
                    same_window(w, before.name, before.resets_at) and w.percent is not None
                    and w.percent < before.percent for w in reading.windows):
                self.state.save(EARLY_RESETS, {**self.state.load_record(EARLY_RESETS), email: reading.checked_at})
                break
        reset_at = self.state.load_record(EARLY_RESETS).get(email, 0)
        rejections = [r for r in self.state.load_record(LIMIT_REJECTIONS).get('windows', []) if r['at'] > reset_at]
        return replace(reading, windows=tuple(
            replace(w, blocked=w.blocked or any(same_window(w, r['window'], r['resets_at']) for r in rejections))
            for w in reading.windows))

    def ownership_record(self, bundle):
        account = bundle['account']
        role = self.accounts.index(self.account_key(account['emailAddress']))
        identity = [account.get(k) for k in ('emailAddress', 'accountUuid', 'organizationUuid')]
        generation = [bundle['oauth'].get(k) for k in ('accessToken', 'refreshToken')]
        return 'verified-owner-' + str(role), oauth_generation([identity, generation])

    def identity_verified(self, bundle):
        """Whether the profile check already confirmed this token generation for this account."""
        return (getattr(self, '_verified_identities', {}).get(bundle['account'].get('emailAddress'))
                == self.ownership_record(bundle)[1])

    def verify_identity(self, bundle, now=None):
        account = bundle['account']
        if self.identity_verified(bundle):
            return
        cache = getattr(self, '_verified_identities', {})
        record, identity = self.ownership_record(bundle)
        actual = self.request_metadata(self.account_key(account.get('emailAddress')),
                                       'profile', now, self.api.profile, bundle['oauth'])
        if not matches_identity(account, actual):
            raise SwitcherError('OAuth token ownership does not match the saved account')
        if self.state.load(record).get('generation') != identity:
            self.state.save(record, {'generation': identity})
        cache[account['emailAddress']] = identity
        self._verified_identities = cache

    @contextmanager
    def writer_operation(self):
        directory = getattr(self.vault, 'writer_lock_directory', self.live.home)
        with self.state.lock('claude-credential-operation', directory=directory), self.state.lock():
            yield

    def capture(self, expected_email):
        with self.writer_operation():
            return self.capture_locked(expected_email)

    def capture_locked(self, expected_email):
        bundle = self.save_login(expected_email)
        expected_email = self.account_key(expected_email)
        runtime = self.state.load('runtime')
        last_verified = runtime.get('verified_active', runtime.get('active'))
        if last_verified in self.accounts and last_verified != expected_email:
            record_switch(self.state, time.time())
        runtime.update(active=expected_email, verified_active=expected_email,
                       settle_until=time.time() + self.config['settle_seconds'])
        self.state.save('runtime', runtime)
        return bundle

    def save_login(self, expected_email):
        """Verify the current Claude login belongs to this roster account and keep it in the vault."""
        expected_email = self.account_key(expected_email)
        if expected_email not in self.accounts:
            raise SwitcherError('Account is not in the configured two-account roster')
        blob, account = self.live.read_snapshot()
        if self.account_key(account['emailAddress']) != expected_email:
            raise SwitcherError(f'Log into the expected account first: {expected_email}')
        fingerprint(blob['claudeAiOauth'])
        bundle = {'oauth': blob['claudeAiOauth'], 'account': account}
        if not refresh_generation(bundle):
            raise SwitcherError('Current login has no refresh token; authorize it before enrollment')
        self.verify_identity(bundle)
        with self.live.locked():
            current, current_account = self.live.read()
            if current['claudeAiOauth'] != bundle['oauth'] or current_account != account:
                raise RetryLater('Claude login changed during enrollment; retry capture')
            self.vault.write(expected_email, bundle)
        roster = self.state.load('roster')
        roster[expected_email] = {'registered': True, 'captured_at': time.time()}
        self.state.save('roster', roster)
        return bundle

    def restore_enrollment(self, previous, unexpected, *, sessions_kept=False):
        """Put the saved previous login back. sessions_kept: open sessions still hold that login, so the
        return records no session restart."""
        # Journal only the generation hash of the unexpected account, never its credentials.
        with self.live.locked_for_write():
            blob, account = self.live.read()
            if account != unexpected:
                raise SwitcherError('Login changed after enrollment; restore using the official login')
            journal = {'restore': previous, 'unexpected_account': account, 'switched_at': time.time(),
                       'unexpected_generation': oauth_generation(blob['claudeAiOauth']),
                       'sessions_kept': sessions_kept}
            self.save_journal(journal)
            self.finish_enrollment_restore(journal, blob, account)

    def finish_enrollment_intent(self, journal, *, restore=False):
        blob, account = self.live.read_snapshot()
        email = self.account_key(account['emailAddress'])
        expected, previous = journal['enrollment'], journal['previous']
        if email == self.account_key(previous['account']['emailAddress']):
            self.capture_locked(email)
            self.clear_journal()
            return email
        if email == expected:
            # Open sessions still hold the previous login; moving them to the enrolled account would
            # restart them twice once the rule moves back after the credential cache settles.
            self.save_login(email)
            self.restore_enrollment(previous, account, sessions_kept=True)
            return email
        # auth login provides no receipt linking an arbitrary third login to its child.
        # Keep it untouched unless the operator explicitly chooses the saved login.
        if restore:
            with self.live.locked_for_write():
                latest, current = self.live.read()
                if current != account or latest['claudeAiOauth'] != blob['claudeAiOauth']:
                    raise RetryLater('Login changed during enrollment recovery; retry later')
                restore_journal = {'restore': previous, 'unexpected_account': account,
                                   'unexpected_generation': oauth_generation(blob['claudeAiOauth']),
                                   'switched_at': time.time(),
                                   'generation': self.state.load('session_refresh').get('generation', 0) + 1}
                self.save_journal(restore_journal)
                self.finish_enrollment_restore(restore_journal, latest, current)
            return self.account_key(previous['account']['emailAddress'])
        raise SwitcherError('A different account is signed in. Use restore-enrollment to restore '
                            'the saved login, or log into the expected account.')

    def finish_enrollment_restore(self, journal, blob, account):
        self.ensure_writer_enabled()
        target = journal['restore']
        if account not in (journal['unexpected_account'], target['account']):
            raise SwitcherError('Login changed during enrollment recovery; manual recovery required')
        if blob['claudeAiOauth'] != target['oauth']:
            if (account != journal['unexpected_account'] or
                    oauth_generation(blob['claudeAiOauth']) != journal['unexpected_generation']):
                raise SwitcherError('Login changed during enrollment recovery; manual recovery required')
            self.vault.write_active(dict(blob, claudeAiOauth=target['oauth']))
        if account != target['account']:
            self.live.write_account(target['account'])
        if 'switched_at' not in journal:
            journal['switched_at'] = time.time()
            self.save_journal(journal)
        if not journal.get('sessions_kept') and (
                journal.get('generation')
                or self.state.load('session_refresh').get('since', 0) < journal['switched_at']):
            record_switch(self.state, journal['switched_at'], journal.get('generation'))
        self.clear_journal()

    def awake(self):
        """False in a dark wake: the Mac can sleep again before an answer arrives (system_awake)."""
        return system_awake()

    def refresh_inactive(self, email, bundle, now, *, measurement=False):
        # A refresh whose answer is lost leaves rotation_pending, which only a new login clears.
        if not self.awake():
            raise RetryLater('Inactive token refresh waits for a full wake')
        refresh_generation(bundle)
        if self.account_key(bundle['account'].get('emailAddress')) != email:
            raise SwitcherError('Saved account identity is inconsistent')
        try:
            self.verify_identity(bundle, now)
        except ApiError as exc:
            if exc.status != 401:
                raise
            record, identity = self.ownership_record(bundle)
            if self.state.load(record).get('generation') != identity:
                raise ApiError('profile', 401, 0, 'owner_unverified') from None
        # The native login can change independently of the switcher's operation lock.
        # Reading metadata under Claude's locks also works for the no-UI measurement path.
        with self.live.locked():
            actual = read_json(self.live.config).get('oauthAccount', {})
            current_email = self.account_key(actual.get('emailAddress'))
            if current_email not in self.accounts or current_email == email:
                raise RetryLater('Login changed before inactive refresh; retry later')
            live = (self.vault.read_active_for_measurement() if measurement else self.vault.read_active())
            known = self.vault.read(current_email)
            oauth = live.get('claudeAiOauth') if isinstance(live, dict) else None
            # An emptied login (EmptyLogin) holds no access token that could be this account's.
            if (not isinstance(oauth, dict) or not known or (
                    oauth.get('accessToken') and oauth['accessToken'] != known['oauth'].get('accessToken'))):
                raise RetryLater('Live token generation changed before inactive refresh; retry later')
            current = self.vault.read(email)
            if current != bundle:
                raise RetryLater('Saved token changed before inactive refresh; retry later')
            if any(oauth.get(key) and oauth[key] == current['oauth'].get(key)
                   for key in ('accessToken', 'refreshToken')):
                raise SwitcherError('Active and inactive credentials overlap; verify enrollment')
            generation = refresh_generation(current)
            if not generation:
                raise SwitcherError('Inactive account needs a new Claude login: no refresh token')
            self.vault.write(email, dict(current, rotation_pending=generation))
        # Claude Code never refreshes this account's token (it is not the live login), so the request
        # leaves Claude's locks free for its own refreshes and settings writes.
        return self._rotate(email, current, generation, now)

    def _rotate(self, email, bundle, generation, now):
        try:
            oauth = self.request_metadata(email, 'token refresh', now, self.api.refresh, bundle['oauth'], now)
        except ApiError as error:
            if error.oauth_error == 'invalid_grant':
                self.vault.write(email, dict(bundle, rejected_refresh=generation))
            elif error.not_sent or (error.status and 400 <= error.status < 500 and error.status != 408):
                self.vault.write(email, bundle)
            raise
        renewed = {'oauth': oauth, 'account': bundle['account']}
        for attempt in range(3):
            try:
                self.vault.write(email, renewed)
                break
            except (KeychainError, OSError):
                if attempt == 2:
                    raise
                time.sleep(0.1 * (attempt + 1))
        return renewed

    def check_version(self, *, recovery_email=None):
        """Run the compatibility check only for a binary or login it has not answered for yet. A pass is
        kept in compatibility.json for the next process; a definite failure only in this process, since
        the operator fixes it outside (a step that did not finish may pass on the next poll)."""
        accounts = self.accounts + (recovery_email,) if recovery_email else self.accounts
        executable = self.config['claude_executable']
        if self.compatibility_failure and self.compatibility_failure[0] == self.compatibility_key(executable):
            raise self.compatibility_failure[1]
        previous = getattr(self, 'compatibility', None) or self.state.load('compatibility')
        try:
            result = check_compatibility(executable, self.config['config_home'], accounts, previous)
        except (IncompatibleLayout, CompatibilityStepFailed):
            raise
        except SwitcherError as error:
            self.compatibility_failure = (self.compatibility_key(executable), error)
            raise
        if result != previous:
            self.state.save('compatibility', result)
        self.compatibility = result

    def compatibility_key(self, executable):
        """The binary and the login a compatibility answer belongs to; None while the binary is missing."""
        try:
            identity = binary_identity(executable)
        except OSError:
            return None
        return identity, read_json(self.live.config).get('oauthAccount')

    def journal(self):
        """The pending-swap journal with its logins, or None when no swap is pending. A journal written
        before the logins moved to their own items carries them inline."""
        head = self.vault.read(JOURNAL)
        if head is None:
            return None
        journal = dict(head)
        for part in journal.pop('parts', ()):
            journal[part] = self.vault.read(f'{JOURNAL}.{part}')
            if journal[part] is None:
                raise SwitcherError('The pending swap journal lost a login; manual recovery required')
        return journal

    def save_journal(self, journal):
        """Write the logins first and the head naming them last, so every head finds its logins."""
        parts = [part for part in JOURNAL_PARTS if part in journal]
        for part in parts:
            self.vault.write(f'{JOURNAL}.{part}', journal[part])
        self.vault.write(JOURNAL, {**{key: value for key, value in journal.items() if key not in parts},
                                   'parts': parts})

    def clear_journal(self):
        """Delete the head first: logins an interrupted delete leaves behind are never read without it."""
        for name in JOURNAL_ITEMS:
            self.vault.delete(name)

    def prepare_write(self, journal, *, allow_network=True):
        self.ensure_writer_enabled()
        if hasattr(self.vault, 'require_unlocked'):
            self.vault.require_unlocked()
        # A browser may already have selected the journaled third account when a new
        # process starts. Validate the native layout before completing just that recovery.
        email = (journal or {}).get('unexpected_account', {}).get('emailAddress')
        if journal and 'enrollment' in journal:
            current = read_json(self.live.config).get('oauthAccount', {})
            email = current.get('emailAddress')
        self.check_version(recovery_email=email)
        if journal is not None:
            self.recover_journal(journal, allow_network=allow_network)

    def recover(self, *, allow_network=True):
        journal = self.journal()
        if journal is not None:
            self.recover_journal(journal, allow_network=allow_network)

    def recover_journal(self, journal, *, allow_network=True):
        if 'enrollment' in journal:
            if not allow_network:
                return
            self.finish_enrollment_intent(journal)
            return
        with self.live.locked_for_write():
            blob, account = self.live.read()
            if 'restore' in journal:
                self.finish_enrollment_restore(journal, blob, account)
                return
        oauth = blob['claudeAiOauth']
        before, after = journal['before'], journal['after']
        allowed = (after['account'], before['account'])
        if self.account_key(account['emailAddress']) not in {self.account_key(entry['emailAddress']) for entry in allowed}:
            raise SwitcherError('Pending swap found a different login; manual recovery required')
        recovered = next((entry['account'] for entry in (after, before)
                          if oauth.get('accessToken') == entry['oauth'].get('accessToken')), None)
        identity_changed = (recovered is not None
                            and self.account_key(account['emailAddress']) == self.account_key(recovered['emailAddress'])
                            and (account.get('accountUuid'), account.get('organizationUuid')) !=
                            (recovered.get('accountUuid'), recovered.get('organizationUuid')))
        if recovered is None or identity_changed:
            if not allow_network:
                return
            # A native refresh can replace the token between the credential and metadata writes.
            limits = self.state.load('api_backoff')
            now = time.time()
            owners = {self.account_key(entry['emailAddress']) for entry in allowed}
            deadline = max(backoff_deadline(limits.get(owner, {}), 'profile', now) for owner in owners)
            if deadline > now:
                raise BackoffWait('profile', 429, deadline - now)
            actual = self.request_metadata('pending-recovery', 'profile', now, self.api.profile, oauth)
            recovered = next((entry for entry in (account, *allowed) if matches_identity(entry, actual)), None)
            if recovered is None:
                raise SwitcherError('Pending swap found a renewed login; manual recovery required')
        with self.live.locked():
            latest, latest_account = self.live.read()
            if latest['claudeAiOauth'] != oauth or latest_account != account:
                raise RetryLater('Claude login changed during recovery; retry later')
            if (self.account_key(account['emailAddress']) == self.account_key(recovered['emailAddress'])
                    and account.get('accountUuid') == recovered.get('accountUuid')
                    and account.get('organizationUuid') == recovered.get('organizationUuid')):
                recovered = account
            recovered_email = self.account_key(recovered['emailAddress'])
            self.backup_active(recovered_email, {'oauth': oauth, 'account': recovered})
            if account != recovered:
                self.live.write_account(recovered, approve_move=True)
            runtime = self.state.load('runtime')
            runtime.update(active=recovered_email, verified_active=recovered_email,
                           settle_until=time.time() + self.config['settle_seconds'])
            if recovered_email == self.account_key(after['account']['emailAddress']):
                runtime['switched_at'] = journal.get('switched_at', time.time())
            self.state.save('runtime', runtime)
            if recovered_email == self.account_key(after['account']['emailAddress']):
                marker = self.state.load('session_refresh')
                if journal.get('generation') or marker.get('since', 0) < runtime['switched_at']:
                    record_switch(self.state, runtime['switched_at'], journal.get('generation'))
            self.clear_journal()

    def switch_to(self, expected, target_email, now, reading=None, token_id=None, *, clock=None,
                  preference=None, policy=None):
        """Preflight outside Claude's locks, then commit a recoverable local swap."""
        self.ensure_writer_enabled()
        clock = clock or (lambda: now)
        if target_email not in self.accounts:
            raise SwitcherError('Target account is not configured')
        if target_email not in self.subscribed_accounts:
            return False
        target = self.vault.read(target_email)
        if target is None:
            raise SwitcherError(f'Account is not enrolled: {target_email}')
        if self.account_key(target['account'].get('emailAddress')) != target_email:
            raise SwitcherError('Saved account identity is inconsistent')
        refresh_generation(target)
        self.verify_identity(target, clock())
        if reading is None:
            reading = self.read_usage(target_email, target['oauth'], clock)
        elif fingerprint(target['oauth']) != token_id:
            raise RetryLater('Target credential changed after the quota reading; retry later')
        pinned = preference and self.account_key(preference.get('preferred')) == target_email
        if policy is None:
            policy = self.pinned_policy if pinned else self.policy
        if not policy.available(reading, clock()):
            raise SwitcherError('Target account no longer has verified capacity')
        with self.state.lock('preference', blocking=True), self.live.locked_for_write():
            if self.vault.read(target_email) != target:
                raise RetryLater('Target credential changed before commit; retry on the next poll')
            blob, account = self.live.read()
            if (any(account.get(key) != expected['account'].get(key)
                    for key in ('emailAddress', 'accountUuid', 'organizationUuid'))
                    or blob['claudeAiOauth'].get('accessToken') != expected['oauth'].get('accessToken')):
                raise RetryLater('Live login changed during preflight; retry on the next poll')
            before = {'oauth': blob['claudeAiOauth'], 'account': account}
            outgoing = self.account_key(account['emailAddress'])
            committed_at = clock()
            if not policy.available(reading, committed_at):
                raise SwitcherError('Target account no longer has verified capacity')
            subscribed = self.subscribed_accounts
            if target_email not in subscribed or (preference is not None and self.preference() != preference):
                return False
            # A removed login wasn't checked against the profile API this cycle. Its saved credential
            # may only be replaced after its owner has been verified, as for any other login.
            if outgoing not in subscribed and self.backup_due(outgoing, before):
                record, identity = self.ownership_record(before)
                saved = self.vault.read(outgoing)
                if (self.state.load(record).get('generation') != identity
                        and (not saved or self.ownership_record(saved)[1] != identity)):
                    raise SwitcherError('The outgoing login changed since enrollment; capture it before switching')
            self.backup_active(outgoing, before)
            generation = self.state.load('session_refresh').get('generation', 0) + 1
            self.save_journal({'before': before, 'after': target, 'switched_at': committed_at,
                               'generation': generation})
            patched = dict(blob)
            patched['claudeAiOauth'] = target['oauth']
            try:
                self.vault.write_active(patched)
                self.live.write_account(target['account'], approve_move=True)
            except Exception as original:
                try:
                    self.rollback_swap(before, target)
                except (KeychainError, SwitcherError, OSError, ValueError) as rollback:
                    if isinstance(original, KeychainError):
                        raise original from rollback
                    raise
                if isinstance(original, KeychainError):
                    raise
                raise SwitcherError('Account swap failed; recovery journal retained if needed') from original
            runtime = self.state.load('runtime')
            runtime.update(active=target_email, verified_active=target_email, switched_at=committed_at,
                           settle_until=clock() + self.config['settle_seconds'])
            self.state.save('runtime', runtime)
            record_switch(self.state, committed_at, generation)
            self.clear_journal()
            return True

    def rollback_swap(self, before, target):
        current_blob, current_account = self.live.read()
        current = current_blob['claudeAiOauth'].get('accessToken')
        if (current == target['oauth'].get('accessToken')
                and self.account_key(current_account['emailAddress']) in self.accounts):
            self.vault.write_active(dict(current_blob, claudeAiOauth=before['oauth']))
            self.live.write_account(before['account'])
            self.clear_journal()
        elif current == before['oauth'].get('accessToken') and current_account == before['account']:
            self.clear_journal()

    def backup_active(self, email, bundle):
        if self.backup_due(email, bundle):
            self.vault.write(email, bundle)

    def backup_due(self, email, bundle):
        """Whether the saved copy differs from this renewable login. An emptied login would replace the last
        renewable copy with one no request can use."""
        return bool(bundle['oauth'].get('accessToken') and refresh_generation(bundle)
                    and self.vault.read(email) != bundle)

    def ensure_writer_enabled(self):
        if self.state.halt():
            raise SwitcherError('Account writer halted; resolve the cause before resume')

    def tick(self, apply=False, now=None):
        clock = time.time if now is None else (lambda: now)
        try:
            # prepare_write checks halt.json before any write.
            with self.writer_operation() if apply else self.state.lock():
                return self._tick_locked(apply, clock)
        except LockBusy:
            return {'observed_at': clock(), 'active': self.state.load('runtime').get('active'),
                    'target': None, 'switched': False, 'apply': apply, 'errors': {}, 'usage': {},
                    'switch_threshold': self.config['threshold'],
                    'reason': 'waiting_for_operation'}

    def _tick_locked(self, apply, clock):
        now, started = clock(), time.monotonic()
        runtime = self.state.load('runtime')
        accounts = self.subscribed_accounts
        if now < runtime.get('retry_after', 0):
            if apply and (journal := self.journal()) is not None:
                self.prepare_write(journal, allow_network=False)
                runtime = self.state.load('runtime')
            return {'observed_at': now, 'active': runtime.get('active'), 'target': None,
                    'switched': False, 'apply': apply, 'errors': {}, 'usage': {},
                    'switch_threshold': self.config['threshold'],
                    'reason': 'waiting_for_retry_after'}
        journal = self.journal()
        snapshot = None
        if apply:
            if accounts or journal is not None:
                self.prepare_write(journal, allow_network=bool(accounts))
                if journal is not None:
                    runtime = self.state.load('runtime')
                if accounts:
                    snapshot = self.live.read_snapshot()
            if journal is None and not self.state.halt():
                self.observe_subscription_plans(snapshot)
                accounts = self.subscribed_accounts
                if accounts and snapshot is None:
                    self.prepare_write(None)
        elif journal is not None:
            raise SwitcherError('A pending swap needs recovery; run once --apply')
        if not accounts:
            report = {'observed_at': now, 'active': None, 'target': None, 'switched': False,
                      'apply': apply, 'errors': {}, 'usage': {}, 'switch_threshold': self.config['threshold'],
                      'reason': 'no_subscribed_accounts'}
            if apply:
                runtime.update(report, sampled_at=now, preferred=None, reauthentication_required=[],
                               error_stages={}, oauth_errors={}, login_expires_soon={}, unrecognized_quota_windows={})
                self.state.save('runtime', runtime)
            else:
                self.state.save('last_observation', report)
            return report
        roster = self.state.load('roster')
        enrolled = all(roster.get(e, {}).get('registered') for e in accounts)
        blob, account = snapshot or self.live.read_snapshot()
        email = self.account_key(account['emailAddress'])
        active = {'oauth': blob['claudeAiOauth'], 'account': account}
        if email not in self.accounts:
            raise SwitcherError('Current Claude login is outside the configured account roster')
        if apply and not enrolled:
            raise SwitcherError('Enroll the subscribed accounts before enabling automatic switching')
        active_error = None
        # Claude Code renews its own token on its next request. Until then a lookup with the expired one
        # answers 401, which says nothing about the login needing a new sign-in (the measurement path skips
        # it the same way).
        live_expiry = active['oauth'].get('expiresAt')
        expired = isinstance(live_expiry, (int, float)) and live_expiry <= (now + 120) * 1000
        try:
            if email in accounts and not active['oauth'].get('accessToken'):
                raise EmptyLogin('Claude Code emptied the active login; /login or a switch replaces it')
            if email in accounts and not expired:
                self.verify_identity(active, clock())
        except (ApiError, EmptyLogin) as error:
            active_error = error
        if apply and email in accounts and self.identity_verified(active) and self.backup_due(email, active):
            # Capture Claude's latest token generation, never a startup-time copy: the copy is written under
            # the locks of a read that still finds it live.
            with self.live.locked():
                latest, identity = self.live.read()
                if identity != account or latest['claudeAiOauth'] != active['oauth']:
                    raise RetryLater('Claude renewed its login; retry on the next poll')
                self.backup_active(email, active)
        settle_until = runtime.get('settle_until', 0)
        if settle_until - now > self.config['settle_seconds']:
            settle_until = 0  # the clock went back after the swap
        preference = self.preference()
        immediate = request_pending(preference, runtime)
        preferred = self.account_key(preference.get('preferred'))
        order = tuple(sorted(accounts, key=lambda candidate: candidate != preferred))
        policy = self.pinned_policy if preferred else self.policy
        previous = runtime.get('usage', {})
        last = {name: reading for name in accounts if name != email and (reading := saved_usage(previous.get(name)))}
        signed_out = [name for name in runtime.get('reauthentication_required', []) if name != email]
        assumed = {name: replace(reading, checked_at=now) for name, reading in last.items()}
        readings, errors, reading_tokens, stages, oauth_errors = {}, {}, {}, {}, {}
        kept, expiring = [], {}
        for candidate in sorted(accounts, key=lambda candidate: candidate != email):
            # An inactive account's last reading stands in unless the rule may move to it now.
            if (candidate != email and email in accounts and apply and not immediate and active_error is None
                    and self.last_reading_holds(previous.get(candidate), now)
                    and policy.choose(self.usable(order, signed_out, preferred), email, {**assumed, **readings},
                                      clock()).target in (None, email)):
                kept.append(candidate)
                continue
            try:
                if candidate == email and active_error:
                    raise active_error
                try:
                    bundle = active if candidate == email else self.vault.read(candidate)
                except KeychainError:
                    errors[candidate] = 'saved_credential_unavailable'
                    continue
                if bundle is None:
                    errors[candidate] = 'not_enrolled'
                    continue
                if self.account_key(bundle.get('account', {}).get('emailAddress')) != candidate:
                    raise SwitcherError('Saved account identity is inconsistent')
                login_end = bundle['oauth'].get('refreshTokenExpiresAt')
                if (isinstance(login_end, (int, float))
                        and login_end / 1000 - now < LOGIN_EXPIRY_NOTICE_SECONDS):
                    expiring[candidate] = login_end / 1000
                if candidate == email and expired:
                    errors[candidate] = 'active_token_needs_native_refresh'
                    continue
                if candidate != email:
                    refresh_generation(bundle)
                expiry = bundle['oauth'].get('expiresAt')
                refreshed = False
                if (candidate != email and isinstance(expiry, (int, float))
                        and expiry <= (now + 120) * 1000):
                    if not apply or (now < settle_until and not immediate):
                        errors[candidate] = 'inactive_token_needs_refresh'
                        continue
                    bundle = self.refresh_inactive(candidate, bundle, clock())
                    refreshed = True
                try:
                    if candidate != email:
                        self.verify_identity(bundle, clock())
                    readings[candidate] = self.read_usage(candidate, bundle['oauth'], clock)
                except ApiError as error:
                    if not (error.status == 401 and candidate != email and apply
                            and (now >= settle_until or immediate)
                            and not refreshed and bundle['oauth'].get('refreshToken')):
                        raise
                    bundle = self.refresh_inactive(candidate, bundle, clock())
                    self.verify_identity(bundle, clock())
                    readings[candidate] = self.read_usage(candidate, bundle['oauth'], clock)
                reading_tokens[candidate] = fingerprint(bundle['oauth'])
            except ApiError as exc:
                if candidate == email and exc.status == 401:
                    active_error = exc
                stages[candidate] = exc.operation
                if exc.oauth_error:
                    oauth_errors[candidate] = exc.oauth_error
                errors[candidate] = exc.code
            except EmptyLogin:
                errors[candidate] = 'login_empty'
            except RetryLater:
                errors[candidate] = 'inactive_token_needs_refresh'
            except SwitcherError:
                errors[candidate] = 'authentication_needs_attention'
            except SavedCredentialError:
                errors[candidate] = 'saved_credential_unavailable'
        expiring.update({name: end for name, end in runtime.get('login_expires_soon', {}).items() if name in kept})
        slept = clock() - now - (time.monotonic() - started) > SLEEP_GAP_SECONDS
        now = clock()
        # An inactive account not read now still orders the earliest-reset rule by its weekly reset. Dated
        # 0, no rule takes that reading for a verified one: a switch uses only a reading from this cycle.
        known = {**{name: replace(reading, checked_at=0) for name, reading in last.items()}, **readings}
        reauth = [name for name in accounts
                  if oauth_errors.get(name) in ('invalid_grant', 'rotation_uncertain', 'owner_unverified')
                  or errors.get(name) == 'login_empty']
        candidates = self.usable(order, [name for name in reauth if name != email], preferred)
        decision = policy.choose(candidates, email if email in accounts else None, known, now)
        if active_error is not None:
            replaceable = (isinstance(active_error, EmptyLogin)
                           or (active_error.status == 401 and self.vault.read(email) == active))
            others = [name for name in candidates if name != email]
            target = policy.choose(others, None, known, now).target if others and preferred != email else None
            if replaceable and target in readings and policy.available(readings[target], now):
                decision = Decision(target, 'active_reauthentication_required')
            else:
                decision = Decision(None, 'active_authentication_unverified')
        if slept:
            decision = Decision(None, 'slept_during_poll')
        report = {'observed_at': now, 'active': email, 'target': decision.target,
                  'reauthentication_required': reauth,
                  'reason': decision.reason, 'apply': apply, 'switched': False, 'error_stages': stages,
                  'switch_threshold': self.config['threshold'],
                  'oauth_errors': oauth_errors,
                  'usage': {e: asdict(u) for e, u in readings.items()}, 'errors': errors,
                  'unrecognized_quota_windows': {e: names for e, u in readings.items()
                                                 if (names := unrecognized_windows(u))},
                  'login_expires_soon': expiring}
        for candidate in accounts:
            if candidate in kept:
                report['usage'][candidate] = previous[candidate]
            elif candidate not in report['usage'] and candidate in previous:
                report['usage'][candidate] = dict(previous[candidate], stale=True)
        if not apply:
            self.state.save('last_observation', report)
            return report
        last_verified = runtime.get('verified_active', runtime.get('active'))
        if active_error is None and email in accounts:
            if last_verified in self.accounts and last_verified != email:
                record_switch(self.state, now)
                report['identity_changed'] = True
            runtime['verified_active'] = email
        switch = decision.target is not None and decision.target != email
        if switch and now < settle_until and not immediate:
            switch, report['reason'] = False, 'waiting_for_credential_cache'
        elif switch and not self.awake():
            switch, report['reason'] = False, 'waiting_for_full_wake'
        runtime.update(active=email, sampled_at=now, usage=report['usage'], errors=errors,
                       policy=self.config.get('policy', DEFAULT_POLICY_NAME),
                       reauthentication_required=reauth, reason=report['reason'], switched=False,
                       preferred=preferred, last_preference=preference, target=decision.target,
                       error_stages=stages, oauth_errors=oauth_errors,
                       unrecognized_quota_windows=report['unrecognized_quota_windows'],
                       login_expires_soon=expiring,
                       preference_error=self.rejected_preference and {
                           key: self.rejected_preference.get(key) for key in ('preferred', 'requested_at')})
        if getattr(self, 'writer_daemon', False):
            runtime['observed_at'] = now
        acknowledge = decision.target is not None and preferred in (None, decision.target)
        if acknowledge and decision.target == email:
            runtime['preference_at'] = preference.get('requested_at')
        self.state.save('runtime', runtime)
        if switch:
            admitting = self.unblocked_policy if decision.reason == 'active_blocked' else policy
            report['switched'] = self.switch_to(active, decision.target, now, readings[decision.target],
                                                reading_tokens[decision.target], clock=clock,
                                                preference=preference, policy=admitting)
            runtime = self.state.load('runtime')
            if not report['switched']:
                if decision.target not in self.subscribed_accounts:
                    report['target'] = runtime['target'] = None
                    report['reason'] = runtime['reason'] = 'subscription_removed'
                else:
                    report['reason'] = runtime['reason'] = 'preference_replaced'
            elif acknowledge:
                runtime['preference_at'] = preference.get('requested_at')
            runtime['switched'] = report['switched']
            self.state.save('runtime', runtime)
        return report

    @staticmethod
    def usable(order, signed_out, preferred):
        """The accounts the automatic rule chooses among. A pinned account stays first even when signed out."""
        return order if preferred else tuple(name for name in order if name not in signed_out)

    def last_reading_holds(self, entry, now):
        """Whether the inactive account's last runtime reading can stand in for a new one: read without error
        within LONGEST_POLL_SECONDS (the dashboard trusts a reading for 10 minutes), no window of it reset
        since, and no dashboard 지금 확인 (usage_request.json) came after it."""
        if not entry or entry.get('stale') or now - entry.get('checked_at', 0) >= LONGEST_POLL_SECONDS:
            return False
        if any(isinstance(w.get('resets_at'), (int, float)) and w['resets_at'] <= now
               for w in entry['windows']):
            return False
        return self.state.load('usage_request').get('requested_at', 0) <= entry['checked_at']

    def next_delay(self, now, observation=None):
        runtime = self.state.load('runtime') if observation is None else observation
        # A failed lookup keeps the last windows (marked stale); they still tell how close the
        # account is, so 429 answers do not shrink the interval.
        active = saved_usage(runtime.get('usage', {}).get(runtime.get('active')))
        settled = runtime.get('reason') == 'account_pinned' or self.settled(runtime, now)
        wake = now + (LONGEST_POLL_SECONDS if settled else poll_interval(self.policy, active))
        if runtime.get('reason') == 'slept_during_poll':
            wake = now
        if 'saved_credential_unavailable' in runtime.get('errors', {}).values():
            wake = min(wake, now + 60)
        if (runtime.get('target') and runtime['target'] != runtime.get('active')
                and runtime.get('settle_until', 0) > now):
            wake = min(wake, runtime['settle_until'])
        # A reset of a window the rules check that no cycle has sampled since calls for one early lookup; an
        # account that stays unreadable (stale) after that waits the ordinary interval.
        sampled_at = runtime.get('sampled_at', runtime.get('observed_at', 0))
        for usage in map(saved_usage, runtime.get('usage', {}).values()):
            for window in usage.binding_windows:
                reset = window.resets_at
                if isinstance(reset, (int, float)) and reset > now:
                    wake = min(wake, reset + 2)
                elif isinstance(reset, (int, float)) and usage.checked_at <= reset and sampled_at <= reset:
                    wake = min(wake, now + self.config['poll_seconds'])
        limits = self.state.load('api_backoff')
        deadlines = [backoff_deadline(limits.get(key, {}), 'usage', now) for key in self.subscribed_accounts]
        waiting = [deadline for deadline in deadlines if deadline > now]
        if waiting and observation is None and request_pending(self.preference(), runtime):
            # The dashboard waits 45 seconds for a switch (usage.py SWITCH_TIMEOUT_SECONDS).
            wake = min(wake, min(waiting))
        elif waiting and len(waiting) == len(deadlines):
            wake = max(wake, min(waiting))
        # Metadata 429/network failures must not become a tight polling loop.
        wake = max(wake, runtime.get('retry_after', 0))
        return max(2, wake - now)

    def settled(self, runtime, now):
        """Whether no lookup before a window resets can change the automatic rule's decision. An account
        waiting for a new login can take over only after the operator logs in."""
        waiting = runtime.get('reauthentication_required', [])
        readings = {email: saved_usage(value) for email, value in runtime.get('usage', {}).items()}
        return self.policy.settled([e for e in self.subscribed_accounts if e not in waiting], runtime.get('active'),
                                   readings, now)
