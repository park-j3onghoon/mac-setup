"""Read usage through the official app-server protocol, without model turns."""

import json
import os
from pathlib import Path
import selectors
import subprocess
import sys
import time

from policy import UsageUnavailable
from profiles import ANSWER_GRACE, credentials, saved_token, usage_account
from rpc import NOTIFICATIONS, STDIO_LINE_LIMIT
from state import snapshot
from unix_ws import write_all


def write_message(process, message, deadline):
    data = (json.dumps(message) + "\n").encode()
    if deadline is None:
        process.stdin.write(data)
        process.stdin.flush()
    else:
        write_all(process.stdin.fileno(), (data,), deadline)


def send(process, method, request_id=None, params=None, *, deadline=None):
    message = {"method": method}
    if request_id is not None:
        message["id"] = request_id
    if params is not None:
        message["params"] = params
    write_message(process, message, deadline)


def read_usage(binary, profile, timeout=20):
    return read_snapshot(binary, profile, timeout)["used_percent"]


def read_snapshot(binary, profile, timeout=20):
    if not (Path(profile) / "auth.json").is_file():
        raise UsageUnavailable("Saved login is missing")
    saved = credentials(profile)
    expected = saved['chatgptAccountId']
    environment = dict(os.environ, CODEX_HOME=str(profile))
    process = subprocess.Popen(
        [str(binary), "app-server"], env=environment,
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
    )
    try:
        result, account = receive_usage(process, timeout, lambda: saved_token(profile) != saved['accessToken'])
        owner = usage_account(result, lambda: account)
        if owner != expected or credentials(profile)['chatgptAccountId'] != expected:
            raise UsageUnavailable("Usage does not belong to the saved workspace")
        return snapshot(dict(result, accountId=owner))
    finally:
        try:
            process.terminate()
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
        finally:
            try:
                process.stdin.close()
            finally:
                process.stdout.close()


def receive_usage(process, timeout, login_saved):
    deadline = time.monotonic() + timeout
    write_deadline = deadline + ANSWER_GRACE
    os.set_blocking(process.stdin.fileno(), False)
    send(process, "initialize", 1, {
        "clientInfo": {"name": "codex-account-launcher", "version": "1.0.0"},
        "capabilities": {"optOutNotificationMethods": NOTIFICATIONS},
    }, deadline=write_deadline)
    waiting = False
    usage = None
    expected = 1
    buffer = bytearray()
    with selectors.DefaultSelector() as selector:
        selector.register(process.stdout, selectors.EVENT_READ)
        while True:
            now = time.monotonic()
            if now >= deadline:
                if waiting:
                    break
                # 답이 없는 서버는 회전된 refresh token을 저장하기 전일 수 있어 바로 끝내지 않는다.
                waiting, deadline = True, deadline + ANSWER_GRACE
                print("[codex] Usage lookup is slow; waiting so a login refresh in progress can finish.",
                      file=sys.stderr)
            if waiting and login_saved():
                break
            for key, _ in selector.select(timeout=min(1, max(0, deadline - now))):
                block = os.read(key.fd, 65536)
                if not block:
                    raise UsageUnavailable("Usage query exited before returning a result")
                search = len(buffer)
                buffer += block
                start = 0
                while (end := buffer.find(b"\n", search)) != -1:
                    if end - start > STDIO_LINE_LIMIT:
                        raise UsageUnavailable("Usage response exceeds the transport size limit")
                    line, start, search = buffer[start:end], end + 1, end + 1
                    answer = handle_message(process, line, expected, deadline=write_deadline)
                    if answer is None:
                        continue
                    request_id, result = answer
                    if request_id == 1:
                        expected = 2
                        continue
                    if request_id == 3:
                        return usage, result
                    if result.get('accountId') is not None:
                        return result, None
                    # usage_account needs this connection's account/read to name the login.
                    usage = result
                    expected = 3
                    send(process, "account/read", 3, {"refreshToken": False}, deadline=write_deadline)
                del buffer[:start]
                if len(buffer) > STDIO_LINE_LIMIT:
                    raise UsageUnavailable("Usage response exceeds the transport size limit")
    raise UsageUnavailable("Usage lookup timed out; no account was selected")


def handle_message(process, line, expected=None, *, deadline=None):
    try:
        message = json.loads(line)
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(message, dict):
        return None
    request_id = message.get("id")
    if 'method' in message:
        if type(request_id) in (int, str):
            reply = {'id': request_id, 'error': {'code': -32601, 'message': 'Unsupported request'}}
            write_message(process, reply, deadline)
        return None
    if type(request_id) is not int or request_id not in (1, 2, 3) or not ('result' in message or 'error' in message):
        return None
    if expected is not None and request_id != expected:
        return None
    if "error" in message:
        # Never include server diagnostics: they may contain credential details.
        raise UsageUnavailable("The official usage query returned an error")
    if request_id == 1:
        send(process, "initialized", deadline=deadline)
        send(process, "account/rateLimits/read", 2, deadline=deadline)
        return request_id, None
    result = message.get("result")
    if not isinstance(result, dict):
        raise UsageUnavailable("The usage response was invalid")
    return request_id, result
