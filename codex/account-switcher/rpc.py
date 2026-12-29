"""JSON-RPC transport using the installed Codex binary and its Unix proxy."""

import json
import inspect
import os
import queue
import re
import selectors
import socket
import subprocess
import threading
import time
import weakref
from contextlib import contextmanager

from policy import UsageUnavailable
from unix_ws import UnixWebSocket, WRITE_TIMEOUT, write_all


REQUEST_TIMEOUT = 30
STDIO_LINE_LIMIT = 128 << 20  # Same ceiling as the local TUI transport.
SERVER_REQUEST_LIMIT = 8
HANDLER_CAPACITY = threading.BoundedSemaphore(SERVER_REQUEST_LIMIT * 2)
# The app-server subscribes every initialized connection to the threads it creates itself
# (sub-agents; app-server/src/lib.rs in 0.169.0). On 2026-11-18 one sub-agent's turn/diff/updated,
# the whole diff of a turn that added 84 MB of files, passed the 16 MiB frame limit and ended the
# reader. A client declines every method that `codex app-server generate-json-schema` lists for
# 0.169.0 except the small ones its notification callback observes.
NOTIFICATIONS = (
    "account/gatewayOAuth/changed", "account/login/completed", "account/rateLimits/updated",
    "account/updated", "app/list/updated", "autoApprovalReview/strictReviewRequired",
    "command/exec/outputDelta", "configWarning", "deprecationNotice", "error",
    "externalAgentConfig/import/completed", "externalAgentConfig/import/progress", "fs/changed",
    "fuzzyFileSearch/sessionCompleted", "fuzzyFileSearch/sessionUpdated", "guardianWarning",
    "hook/completed", "hook/started", "item/agentMessage/delta",
    "item/autoApprovalReview/completed", "item/autoApprovalReview/started",
    "item/commandExecution/outputDelta", "item/commandExecution/terminalInteraction",
    "item/completed", "item/fileChange/outputDelta", "item/fileChange/patchUpdated",
    "item/mcpToolCall/progress", "item/plan/delta", "item/reasoning/summaryPartAdded",
    "item/reasoning/summaryTextDelta", "item/reasoning/textDelta", "item/started",
    "mcpServer/event/stream/notification", "mcpServer/oauthLogin/completed",
    "mcpServer/startupStatus/updated", "model/rerouted", "model/safetyBuffering/updated",
    "model/verification", "modelProvider/authRecoveryCompleted",
    "modelProvider/authRecoveryStarted", "process/exited", "process/outputDelta", "project/changed",
    "remoteControl/status/changed", "serverRequest/resolved", "skills/changed", "thread/archived",
    "thread/attachment/updated", "thread/closed", "thread/compacted", "thread/deleted",
    "thread/environment/connected", "thread/environment/disconnected", "thread/goal/cleared",
    "thread/goal/updated", "thread/name/updated", "thread/prediction/updated",
    "thread/project/updated", "thread/queue/changed", "thread/readState/changed",
    "thread/realtime/closed", "thread/realtime/error", "thread/realtime/item/completed",
    "thread/realtime/item/started", "thread/realtime/item/transcript/delta",
    "thread/realtime/itemAdded", "thread/realtime/outputAudio/delta", "thread/realtime/sdp",
    "thread/realtime/started", "thread/realtime/transcript/delta",
    "thread/realtime/transcript/done", "thread/reverted", "thread/section/changed",
    "thread/settings/updated", "thread/started", "thread/status/changed",
    "thread/tokenUsage/updated", "thread/unarchived", "turn/completed", "turn/diff/updated",
    "turn/moderationMetadata", "turn/plan/updated", "turn/started", "warning",
    "windows/worldWritableWarning", "windowsSandbox/setupCompleted",
)
# 유휴 판단과 다른 연결이 바꾼 서버 계정(로그인이나 로그아웃) 확인에 쓰는 작은 알림이다.
OBSERVED_NOTIFICATIONS = (
    "account/updated", "thread/status/changed", "thread/started", "turn/started", "thread/queue/changed",
    "thread/goal/updated", "thread/goal/cleared", "turn/completed",
)


class RpcRejected(UsageUnavailable):
    """The server explicitly rejected the request; a transport failure is uncertain."""

    no_history = False
    no_active_turn = False
    thread_missing = False
    # 메모리에도 없고 저장된 기록도 없어 읽을 수 없는 대화(끝난 임시 대화, 처음 보는 ID). 저장된 대화는 내려가 있어도
    # thread/read가 notLoaded 상태로 읽힌다(12-07 실제 공유 서버에서 확인).
    thread_unloaded = False
    method_missing = False


class RpcNotSent(UsageUnavailable):
    """The transport failed before writing any of this request."""


_sending = threading.local()


@contextmanager
def guard_request(method, guard):
    previous = getattr(_sending, 'guard', None)
    _sending.guard = (method, guard)
    try:
        with guard():
            pass
        yield
    finally:
        _sending.guard = previous


def version_from_initialize(result):
    agent = result.get("userAgent") if isinstance(result, dict) else None
    if isinstance(agent, str):
        match = re.match(r"[^/\s]+/([0-9][A-Za-z0-9.+-]*)(?:\s|$)", agent)
        if match:
            return match[1]
    return None


class Rpc:
    def __init__(self, binary, home, socket_path=None, handlers=None, notification=None, *, cancel=None):
        if cancel is not None and cancel.is_set():
            raise RpcNotSent("Codex connection cancelled")
        self.process = self.websocket = None
        self.closing = threading.Event()
        self.reader_wakeup = None
        self.workers = set()
        self.cleanup_lock = threading.Lock()
        self.timeouts = {}
        self.handlers = handlers or {}
        self.notification = notification
        self.pending = {}
        self.lock = threading.Lock()
        self.write_lock = threading.Lock()
        self.handler_slots = threading.BoundedSemaphore(SERVER_REQUEST_LIMIT)
        self.serial = 0
        self.closed = False
        self.reader = threading.Thread(target=self._read, daemon=True)
        try:
            if socket_path:
                self.websocket = UnixWebSocket(socket_path)
            else:
                self.process = subprocess.Popen(
                    [str(binary), "app-server"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL, env=dict(os.environ, CODEX_HOME=str(home)),
                )
                self.reader_wakeup = socket.socketpair()
                os.set_blocking(self.process.stdin.fileno(), False)
            self.reader.start()
            result = self.request("initialize", {
                "clientInfo": {"name": "codex-account-switcher", "version": "2.0.0"},
                "capabilities": {"experimentalApi": True,
                                 "optOutNotificationMethods": [method for method in NOTIFICATIONS
                                     if not notification or method not in OBSERVED_NOTIFICATIONS]},
            }, cancel=cancel)
            self.version = version_from_initialize(result)
            self.send({"method": "initialized"})
        except BaseException:
            self.close()
            raise

    def send(self, message, deadline=None, *, cancel=None):
        deadline = time.monotonic() + WRITE_TIMEOUT if deadline is None else deadline
        while True:
            remaining = max(0, deadline - time.monotonic())
            if remaining == 0 or cancel is not None and cancel.is_set():
                raise RpcNotSent('Codex write lock timed out')
            if self.write_lock.acquire(timeout=min(.05, remaining) if cancel is not None else remaining):
                break
        try:
            if self.closed:
                raise RpcNotSent("Codex connection is closed")
            try:
                payload = json.dumps(message).encode()
            except (TypeError, ValueError, RecursionError) as error:
                raise RpcNotSent("Codex request could not be serialized") from error
            try:
                fenced = getattr(_sending, 'guard', None)
                guard = fenced[1] if fenced and fenced[0] == message.get('method') else None
                options = {}
                if guard is not None:
                    with guard():
                        pass
                    options['guard'] = guard
                if cancel is not None:
                    options['cancel'] = cancel
                if self.websocket:
                    self.websocket.send(payload, deadline=deadline, **options)
                else:
                    write_all(self.process.stdin.fileno(), (payload + b'\n',), deadline, **options)
            except RpcNotSent as error:
                if getattr(error, 'bytes_written', 0):
                    self.closed = True
                    self.wake_reader()
                    if self.websocket:
                        self.websocket.close()
                    elif self.process:
                        self.process.terminate()
                raise
            except (ValueError, OSError) as error:
                if isinstance(error, TimeoutError) and getattr(error, 'bytes_written', None) == 0:
                    raise RpcNotSent("Codex request was not sent") from error
                self.closed = True
                self.wake_reader()
                if self.websocket:
                    self.websocket.close()
                elif self.process:
                    self.process.terminate()
                if getattr(error, 'bytes_written', 0 if isinstance(error, ValueError) else None) == 0:
                    raise RpcNotSent("Codex request was not sent") from error
                raise UsageUnavailable("Codex connection ended") from error
        finally:
            self.write_lock.release()

    def request(self, method, params=None, timeout=REQUEST_TIMEOUT, *, cancel=None):
        deadline = time.monotonic() + timeout
        with self.lock:
            self.serial += 1
            request_id = self.serial
            response = queue.SimpleQueue()
            self.pending[request_id] = response
        try:
            message = {"id": request_id, "method": method, "params": params or {}}
            if cancel is None:
                self.send(message, deadline)
            else:
                self.send(message, deadline, cancel=cancel)
            try:
                while True:
                    remaining = max(0, deadline - time.monotonic())
                    if cancel is not None and cancel.is_set():
                        raise UsageUnavailable('Codex request cancelled')
                    try:
                        message = response.get(timeout=min(.05, remaining) if cancel is not None else remaining)
                        break
                    except queue.Empty:
                        if cancel is None or time.monotonic() >= deadline:
                            raise
            except queue.Empty as error:
                # 호출자의 남은 예산으로 줄인 제한시간을 넘긴 것은 서버가 멈췄다는 근거가 아니다(S-043).
                # stdio 서버는 회전된 refresh token을 저장하는 중일 수 있어 응답이 늦어도 여기서 내리지 않는다(S-002).
                if self.websocket and timeout >= REQUEST_TIMEOUT and method.endswith(('/read', '/list', '/get')):
                    with self.lock:
                        self.timeouts[method] = self.timeouts.get(method, 0) + 1
                        stalled = self.timeouts[method] >= 2
                    if stalled:
                        self.close()
                raise UsageUnavailable(f"Codex {method} timed out") from error
            if message.get('_connection_closed'):
                raise UsageUnavailable('Codex connection ended')
            with self.lock:
                self.timeouts.pop(method, None)
            if "error" in message:
                if not isinstance(message['error'], dict):
                    raise UsageUnavailable('Invalid Codex error response')
                if method == 'thread/goal/get' and message['error'].get('message') == 'goals feature is disabled':
                    return {'goal': None}
                # 서버의 거절 이유를 붙여 감독 상태와 실행 메시지만 보고 원인을 알게 한다(12-08 설정 오류가 이름만 남았던 사고).
                rejected = RpcRejected(f"Codex {method} failed: {message['error'].get('message')}")
                # 0.172.0 app-server는 모르는 메서드를 요청 해석 오류로 거절한다(바이너리 문자열 「Invalid request: 」,
                # 「unknown variant `」로 2026-12-01 확인). 표준 JSON-RPC의 -32601도 같은 뜻으로 받는다.
                rejected.method_missing = (message['error'].get('code') == -32601
                                           or f'unknown variant `{method}`' in str(message['error'].get('message')))
                if method == 'turn/interrupt':
                    rejected.no_active_turn = message['error'].get('message') == 'no active turn to interrupt'
                if method == 'thread/read':
                    thread_id = (params or {}).get('threadId')
                    detail = message['error'].get('message')
                    rejected.thread_missing = detail == f'thread not found: {thread_id}'
                    rejected.thread_unloaded = detail == f'thread not loaded: {thread_id}'
                if method == 'thread/turns/list':
                    thread_id = (params or {}).get('threadId')
                    rejected.no_history = message['error'].get('message') == (
                        f'thread {thread_id} is not materialized yet; '
                        'thread/turns/list is unavailable before first user message')
                raise rejected
            return message.get("result") or {}
        finally:
            with self.lock:
                self.pending.pop(request_id, None)

    def _read(self):
        try:
            source = self.websocket.messages() if self.websocket else self.stdio_lines()
            for line in source:
                try:
                    message = json.loads(line)
                except (ValueError, RecursionError):
                    del line
                    continue
                if (not isinstance(message, dict)
                        or ('method' in message and not isinstance(message['method'], str))
                        or ('id' in message and type(message['id']) not in (int, str))):
                    del message, line
                    continue
                if "method" in message and "id" in message:
                    handler = self.handlers.get(message["method"])
                    if handler is None:
                        # 서버는 같은 요청을 구독한 모든 연결에 보내고 먼저 온 응답을 쓴다. 승인과
                        # 입력 요청은 사용자가 TUI에서 답하도록 이 연결은 응답하지 않는다.
                        del message, line
                        continue
                    if not self.handler_slots.acquire(blocking=False):
                        raise UsageUnavailable('Too many pending server requests')
                    if not HANDLER_CAPACITY.acquire(blocking=False):
                        self.handler_slots.release()
                        raise UsageUnavailable('Server request workers are busy')
                    worker = None
                    try:
                        worker = threading.Thread(target=Rpc.respond, args=(
                            weakref.ref(self), handler, self.closing, self.handler_slots, message), daemon=True)
                        with self.lock:
                            self.workers.add(worker)
                        worker.start()
                    except BaseException:
                        with self.lock:
                            self.workers.discard(worker)
                        self.handler_slots.release()
                        HANDLER_CAPACITY.release()
                        raise
                elif "id" in message and ("error" in message or "result" in message):
                    with self.lock:
                        target = self.pending.pop(message["id"], None)
                    if target is not None:
                        target.put_nowait(message)
                    del target
                elif self.notification and 'method' in message:
                    self.notification(message['method'], message.get('params') or {})
                del message, line
        except (OSError, EOFError, ValueError, RuntimeError, UsageUnavailable):
            pass
        finally:
            self.wake_reader()
            if self.websocket:
                self.websocket.close()
            with self.lock:
                # Nobody is left to deliver replies; later requests must fail now, not time out.
                self.closed = True
                for target in self.pending.values():
                    target.put_nowait({'_connection_closed': True})
            if self.process:
                try:
                    self.close_process()
                finally:
                    self.close_wakeup()

    def wake_reader(self):
        self.closing.set()
        if self.reader_wakeup:
            try:
                self.reader_wakeup[1].shutdown(socket.SHUT_WR)
            except OSError:
                pass

    def close_wakeup(self):
        pair = self.reader_wakeup
        if pair:
            try:
                pair[0].close()
            finally:
                pair[1].close()

    def stdio_lines(self):
        fd = self.process.stdout.fileno()
        buffered = bytearray()
        with selectors.DefaultSelector() as selector:
            selector.register(fd, selectors.EVENT_READ)
            selector.register(self.reader_wakeup[0], selectors.EVENT_READ)
            while not self.closing.is_set():
                ready = selector.select()
                if self.closing.is_set() or any(key.fileobj is self.reader_wakeup[0] for key, _ in ready):
                    return
                chunk = os.read(fd, 65536)
                if not chunk:
                    return
                search = len(buffered)
                buffered.extend(chunk)
                start = 0
                while (end := buffered.find(b'\n', search)) != -1:
                    if end - start > STDIO_LINE_LIMIT:
                        raise OSError('Oversized Codex stdio message')
                    if self.closing.is_set():
                        return
                    yield buffered[start:end]
                    start = search = end + 1
                del buffered[:start]
                if len(buffered) > STDIO_LINE_LIMIT:
                    raise OSError('Oversized Codex stdio message')

    @staticmethod
    def respond(owner, handler, cancelled, slots, message):
        try:
            if cancelled.is_set():
                return
            try:
                params = message.get("params") or {}
                if 'cancel' in inspect.signature(handler).parameters:
                    result = handler(params, cancel=cancelled)
                else:
                    result = handler(params)
                reply = {"id": message["id"], "result": result}
            except Exception:
                reply = {"id": message["id"], "error": {
                    "code": -32603, "message": "Account refresh unavailable",
                }}
            connection = owner()
            if connection and not cancelled.is_set():
                connection.send(reply)
        except (OSError, UsageUnavailable):
            pass
        finally:
            connection = owner()
            if connection:
                with connection.lock:
                    connection.workers.discard(threading.current_thread())
            slots.release()
            HANDLER_CAPACITY.release()

    def close(self):
        self.closed = True
        self.wake_reader()
        if self.websocket:
            self.websocket.close()
        if self.process and self.process.poll() is None:
            self.process.terminate()
        if self.reader.ident is not None and self.reader is not threading.current_thread():
            self.reader.join(timeout=.5)
        if self.process:
            self.close_process()
            if self.reader.ident is None or not self.reader.is_alive():
                self.close_wakeup()
        with self.lock:
            workers = tuple(self.workers)
        deadline = time.monotonic() + 1
        for worker in workers:
            if worker is not threading.current_thread() and worker.ident is not None:
                worker.join(timeout=max(0, deadline - time.monotonic()))

    def close_process(self):
        with self.cleanup_lock:
            if self.process.stdin.closed and self.process.stdout.closed:
                return
            if self.process.poll() is None:
                self.process.terminate()
            try:
                self.process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()
            try:
                self.process.stdin.close()
            finally:
                self.process.stdout.close()
