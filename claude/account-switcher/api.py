"""Metadata-only requests to Anthropic. No model calls, redirects, or proxies."""

from datetime import datetime
from email.utils import parsedate_to_datetime
from http.client import HTTPException, HTTPSConnection
import json
import math
import ssl
import time
from urllib.parse import urlsplit

from storage import SwitcherError
from switchcore.quota import Usage, Window


RESPONSE_LIMIT = 262144
OAUTH_ERRORS = ('invalid_grant', 'invalid_client', 'invalid_request', 'invalid_scope',
                'unsupported_grant_type', 'unauthorized_client')
MODEL_LIMITS = ('seven_day_opus', 'seven_day_sonnet', 'seven_day_oauth_apps',
                'seven_day_cowork', 'seven_day_omelette')
# The window each known limits kind fills; a weekly_scoped window is named by its scope.
LIMIT_KINDS = {'session': 'five_hour', 'weekly_all': 'seven_day', 'weekly_scoped': None}
# The model names Claude Code 2.1.337 knows. Its other model settings (default, best, opusplan) pick a model
# by plan or mode.
MODEL_FAMILIES = ('sonnet', 'opus', 'haiku', 'fable', 'mythos')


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


def epoch(value):
    if value is None:
        return None
    if isinstance(value, str):
        return datetime.fromisoformat(value.replace('Z', '+00:00')).timestamp()
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError('Invalid timestamp')
    return float(value)


def retry_seconds(value):
    """A Retry-After header in seconds, never under 30; an HTTP date counts from now, anything else is 60."""
    try:
        retry = int(value)
    except (ValueError, TypeError):
        try:
            retry = math.ceil(parsedate_to_datetime(value).timestamp() - time.time())
        except (ValueError, TypeError, OverflowError, OSError):
            retry = 60
    return max(30, retry)


def oauth_error_code(raw):
    """The OAuth error code of a refused token refresh when it is a known one, never other server text."""
    try:
        body = json.loads(raw[:8192])
    except ValueError:
        return None
    code = body.get('error') if isinstance(body, dict) else None
    if isinstance(code, dict):
        code = code.get('type')
    return code if isinstance(code, str) and code in OAUTH_ERRORS else None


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
    # Every legacy model limit, scoped weekly limit and seven_day_* limit this code does not know yet
    # becomes a window (seven_day_breakdown holds no utilization).
    newer = [name for name in data if name.startswith('seven_day_') and name not in MODEL_LIMITS]
    for name in (*MODEL_LIMITS, *newer):
        window = data.get(name)
        if name not in MODEL_LIMITS and not reported(window, 'utilization'):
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
        name = LIMIT_KINDS.get(kind)
        if name is None:
            scope = json.dumps(limit.get('scope', {}), sort_keys=True)
            name = scope if kind == 'weekly_scoped' else f'{kind}:{scope}'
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


def window_model(name):
    """The model (model_family) a weekly limit on that one model applies to, such as seven_day_opus or a
    weekly_scoped limit whose scope names only a model; None for any other window."""
    if name in MODEL_LIMITS:
        return model_family(name.removeprefix('seven_day_'))
    if not name.startswith('{'):
        return None
    scope = json.loads(name)
    model = scope.pop('model', None)
    if not isinstance(model, dict) or any(value is not None for value in scope.values()):
        return None
    return model_family(model.get('id') or model.get('display_name'))


def model_family(model):
    """The model a Claude Code model alias (opus, fable[1m]) or model id (claude-opus-5-5) names; None for
    anything else."""
    if not isinstance(model, str):
        return None
    name = model.lower().split('[')[0]
    if name.startswith('claude-'):
        name = name.split('-')[1]
    return name if name in MODEL_FAMILIES else None


def unrecognized_windows(usage):
    """Names of the windows parse_usage made from limits it does not know by name."""
    return [w.name for w in usage.windows
            if w.name not in ('five_hour', 'seven_day', *MODEL_LIMITS) and not w.name.startswith('{')]


class Anthropic:
    ORIGINS = ('https://api.anthropic.com/', 'https://platform.claude.com/')
    CLIENT_ID = '9d1c250a-e61b-44d9-88ed-5944d1962f5e'
    # A lookup reuses the previous lookup's connection to the same host for this long: a cycle reads both
    # accounts back to back. A token refresh, whose lost answer costs a new login, gets a new connection.
    REUSE_SECONDS = 30

    def __init__(self):
        self.context = ssl.create_default_context()
        self.kept = {}  # host -> (connection, time.monotonic() of its last answer)

    def connect(self, host):
        """A new connection. http.client reads no proxy settings and follows no redirect."""
        return HTTPSConnection(host, timeout=5, context=self.context)

    def request(self, path, token=None, payload=None, operation='request'):
        if not path.startswith(self.ORIGINS):
            raise SwitcherError('Anthropic request origin is not allowed')
        url = urlsplit(path)
        headers = {'User-Agent': 'local-claude-account-switcher/1',
                   'Content-Type': 'application/json', 'anthropic-beta': 'oauth-2025-04-20'}
        if token:
            headers['Authorization'] = 'Bearer ' + token
        body = None if payload is None else json.dumps(payload).encode()
        connection, answered_at = self.kept.pop(url.hostname, (None, 0))
        reused = connection is not None and body is None and time.monotonic() - answered_at <= self.REUSE_SECONDS
        if not reused:
            if connection is not None:
                connection.close()
            connection = self.connect(url.hostname)
        try:
            if connection.sock is None:
                connection.connect()
        except OSError:
            # connect() only opens TCP and completes the TLS handshake, so no byte of the request has gone out.
            connection.close()
            error = ApiError(operation)
            error.not_sent = True
            raise error from None
        try:
            connection.request('GET' if body is None else 'POST', url.path, body=body, headers=headers)
            response = connection.getresponse()
            try:
                raw = response.read(RESPONSE_LIMIT + 1)
            finally:
                if response.will_close:
                    response.close()
        except (OSError, HTTPException) as exc:
            connection.close()
            if reused and isinstance(exc, ConnectionError):
                # The server closed the kept connection while it sat idle (http.client.RemoteDisconnected is a
                # ConnectionResetError). The lookup, a GET, goes again once on a new connection.
                return self.request(path, token, payload, operation)
            raise ApiError(operation) from None
        if body is not None or response.status >= 300 or len(raw) > RESPONSE_LIMIT or response.will_close:
            connection.close()
        else:
            self.kept[url.hostname] = (connection, time.monotonic())
        if response.status >= 300:
            refused = operation == 'token refresh' and response.status == 400
            raise ApiError(operation, response.status, retry_seconds(response.getheader('Retry-After', '60')),
                           oauth_error_code(raw) if refused else None)
        if len(raw) > RESPONSE_LIMIT:
            raise ApiError(operation + ' response too large')
        try:
            data = json.loads(raw)
        except ValueError:
            raise ApiError(operation) from None
        if not isinstance(data, dict):
            raise SchemaChanged(operation + ' response schema')
        return data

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
