"""Metadata-only requests to Anthropic. No model calls, redirects, or proxies."""

from datetime import datetime
from email.utils import parsedate_to_datetime
from http.client import HTTPException
import errno
import json
import math
import socket
import ssl
import time
from urllib.error import HTTPError, URLError
from urllib.request import (Request, HTTPSHandler, HTTPRedirectHandler,
                            ProxyHandler, build_opener)

from storage import SwitcherError
from switchcore.quota import Usage, Window


MODEL_LIMITS = ('seven_day_opus', 'seven_day_sonnet', 'seven_day_oauth_apps',
                'seven_day_cowork', 'seven_day_omelette')
# The window each known limits kind fills; a weekly_scoped window is named by its scope.
LIMIT_KINDS = {'session': 'five_hour', 'weekly_all': 'seven_day', 'weekly_scoped': None}


class ApiError(SwitcherError):
    def __init__(self, operation, status=None, retry_after=60, oauth_error=None):
        super().__init__(f'Anthropic {operation} failed: status={status or "unavailable"}')
        self.operation = operation
        self.oauth_error = oauth_error
        self.status = status
        self.retry_after = retry_after
        self.not_sent = False

    @property
    def code(self):
        """The failure as runtime.json errors name it: the server's HTTP status, else no answer."""
        return f'http_{self.status}' if self.status else 'metadata_unavailable'


class BackoffWait(ApiError):
    """A lookup the switcher did not send because the server's Retry-After has not passed."""
    code = 'backoff_wait'


class SchemaChanged(ApiError):
    """An answer in a shape this code cannot read; it stays until the code changes."""
    code = 'schema_changed'


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def epoch(value):
    if value is None:
        return None
    if isinstance(value, str):
        return datetime.fromisoformat(value.replace('Z', '+00:00')).timestamp()
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError('Invalid timestamp')
    return float(value)


def parse_usage(data, now):
    windows = []
    for name in ('five_hour', 'seven_day'):
        window = data.get(name)
        if window is None:
            continue
        if not isinstance(window, dict) or 'utilization' not in window:
            raise SchemaChanged('usage schema')
        windows.append(Window(name, window['utilization'], epoch(window.get('resets_at')),
                              window.get('locked_reason') not in (None, '')))
    # Legacy model limits and the newer scoped weekly windows are both binding, and so is a
    # seven_day_* limit this code does not know yet (seven_day_breakdown holds no utilization).
    newer = [name for name in data if name.startswith('seven_day_') and name not in MODEL_LIMITS]
    for name in (*MODEL_LIMITS, *newer):
        window = data.get(name)
        if name in newer and not reported(window, 'utilization'):
            continue
        if window is not None:
            if not isinstance(window, dict) or 'utilization' not in window:
                raise SchemaChanged('model quota schema')
            windows.append(Window(name, window['utilization'], epoch(window.get('resets_at')),
                                  window.get('locked_reason') not in (None, '')))
    limits = data.get('limits', [])
    if not isinstance(limits, list):
        raise SchemaChanged('scoped quota schema')
    for limit in limits:
        if not isinstance(limit, dict):
            raise SchemaChanged('scoped quota schema')
        kind = limit.get('kind')
        if kind not in LIMIT_KINDS and not reported(limit, 'percent'):
            continue
        if 'percent' not in limit:
            raise SchemaChanged('scoped quota schema')
        scope = json.dumps(limit.get('scope', {}), sort_keys=True)
        name = LIMIT_KINDS.get(kind) or (scope if kind == 'weekly_scoped' else f'{kind}:{scope}')
        windows.append(Window(name, limit['percent'], epoch(limit.get('resets_at')),
                              limit.get('locked_reason') not in (None, '')))
    if not windows:
        raise SchemaChanged('usage schema: no quota windows')
    combined = {}
    for window in windows:
        previous = combined.get(window.name)
        if previous is not None:
            percents = (previous.percent, window.percent)
            resets = (r for r in (previous.resets_at, window.resets_at) if r is not None)
            window = Window(window.name, None if None in percents else max(percents),
                            min(resets, default=None), previous.blocked or window.blocked)
        combined[window.name] = window
    # Every plan reports the weekly window, so a reading without it proves no capacity. A weekly-only plan
    # reports no five_hour window (one of the two accounts in runtime.json, 2026-12-01), so it may be missing.
    combined.setdefault('seven_day', Window('seven_day', None, None))
    return Usage(now, tuple(combined.values()))


def reported(limit, key):
    """Whether a limit this code does not know yet reports a percentage under `key`."""
    return isinstance(limit, dict) and limit.get(key) is not None


def unrecognized_windows(usage):
    """Names of the windows parse_usage made from limits it does not know by name."""
    return [w.name for w in usage.windows
            if w.name not in ('five_hour', 'seven_day', *MODEL_LIMITS) and not w.name.startswith('{')]


class Anthropic:
    ORIGINS = ('https://api.anthropic.com/', 'https://platform.claude.com/')
    CLIENT_ID = '9d1c250a-e61b-44d9-88ed-5944d1962f5e'

    def __init__(self):
        self.opener = build_opener(ProxyHandler({}), NoRedirect(),
                                   HTTPSHandler(context=ssl.create_default_context()))

    def request(self, path, token=None, payload=None, operation='request'):
        if not path.startswith(self.ORIGINS):
            raise SwitcherError('Anthropic request origin is not allowed')
        headers = {'User-Agent': 'local-claude-account-switcher/1',
                   'Content-Type': 'application/json', 'anthropic-beta': 'oauth-2025-04-20'}
        if token:
            headers['Authorization'] = 'Bearer ' + token
        request = Request(path, data=None if payload is None else json.dumps(payload).encode(),
                          headers=headers)
        try:
            with self.opener.open(request, timeout=5) as response:
                raw = response.read(262145)
                if len(raw) > 262144:
                    raise ApiError(operation + ' response too large')
                data = json.loads(raw)
                if not isinstance(data, dict):
                    raise SchemaChanged(operation + ' response schema')
                return data
        except HTTPError as exc:
            value = exc.headers.get('Retry-After', '60')
            try:
                retry = int(value)
            except (ValueError, TypeError):
                try:
                    retry = math.ceil(parsedate_to_datetime(value).timestamp() - time.time())
                except (ValueError, TypeError, OverflowError, OSError):
                    retry = 60
            retry = max(30, retry)
            oauth_error = None
            if operation == 'token refresh' and exc.code == 400:
                try:
                    body = json.loads(exc.read(8192))
                    code = body.get('error') if isinstance(body, dict) else None
                    if isinstance(code, dict):
                        code = code.get('type')
                    if isinstance(code, str) and code in (
                            'invalid_grant', 'invalid_client', 'invalid_request', 'invalid_scope',
                            'unsupported_grant_type', 'unauthorized_client'):
                        oauth_error = code
                except (OSError, ValueError, HTTPException):
                    pass
            exc.close()
            raise ApiError(operation, exc.code, retry, oauth_error) from None
        except URLError as exc:
            error = ApiError(operation)
            error.not_sent = (isinstance(exc.reason, (socket.gaierror, ConnectionRefusedError))
                              or getattr(exc.reason, 'errno', None) in (errno.ENETUNREACH, errno.EHOSTUNREACH))
            raise error from None
        except (TimeoutError, OSError, ValueError, HTTPException):
            raise ApiError(operation) from None

    def profile(self, oauth):
        data = self.request('https://api.anthropic.com/api/oauth/profile',
                            oauth['accessToken'], operation='profile')
        account = data.get('account', {})
        if not isinstance(account, dict) or not account.get('email') or not account.get('uuid'):
            raise SchemaChanged('profile schema')
        organization = data.get('organization')
        return dict(account, organizationUuid=(organization.get('uuid')
                    if isinstance(organization, dict) else None))

    def usage(self, oauth, now):
        data = self.request('https://api.anthropic.com/api/oauth/usage',
                            oauth['accessToken'], operation='usage')
        try:
            return parse_usage(data, now)
        except (TypeError, ValueError, OverflowError):
            raise SchemaChanged('usage schema') from None

    def refresh(self, oauth, now):
        refresh_token = oauth.get('refreshToken')
        if not refresh_token:
            raise SwitcherError('Inactive account needs a new Claude login: no refresh token')
        data = self.request('https://platform.claude.com/v1/oauth/token', payload={
            'grant_type': 'refresh_token', 'refresh_token': refresh_token,
            'client_id': self.CLIENT_ID}, operation='token refresh')
        ttl = data.get('expires_in')
        if (not isinstance(data.get('access_token'), str) or not data['access_token']
                or isinstance(ttl, bool) or not isinstance(ttl, (int, float))
                or not math.isfinite(ttl) or ttl <= 0):
            raise SchemaChanged('token refresh schema')
        result = dict(oauth)
        result.update(accessToken=data['access_token'], expiresAt=(now + ttl) * 1000)
        if data.get('refresh_token'):
            result['refreshToken'] = data['refresh_token']
        if data.get('scope'):
            result['scopes'] = data['scope'].split()
        return result
