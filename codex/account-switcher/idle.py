"""터미널의 입력·출력을 유지한 채 자신의 유휴 thread 구독만 반환한다."""

from collections import Counter, defaultdict, deque
import base64
import errno
import hashlib
import heapq
import json
import math
import os
from pathlib import Path
import queue
import re
import select
import selectors
import signal
import socket
import struct
import sys
import threading
import time

from base import (DRAIN_REPORT, RUNTIME, SWITCH_GATE, SWITCH_HOLD_SECONDS, UsageUnavailable, is_switching_accounts,
                  needs_account_check, peer_process, request_usage, save)
from plugin_hooks import PluginHooks
from unix_ws import SINGLE_WRITE, UnixWebSocket, prepare_stream, read_handshake, wait_ready


RESUME_FIELDS = {"model", "modelProvider", "serviceTier", "cwd", "runtimeWorkspaceRoots",
                 "approvalPolicy", "approvalsReviewer", "sandbox", "permissions", "config",
                 "baseInstructions", "developerInstructions", "personality"}
# Requests that only read a thread or mark it read (0.172.0 schema) neither wake nor keep it loaded.
READ_METHODS = {"thread/read", "thread/turns/list", "thread/items/list", "thread/goal/get",
                "thread/queue/list", "thread/attachment/list", "thread/backgroundTerminals/list",
                "thread/readState/update", "thread/timeline/list", "thread/items/read", "thread/realtime/list"}
# Cold resume restores the model and reasoning settings from the thread's persisted history.
MODEL_OVERRIDES = {"model", "model_provider", "model_reasoning_effort"}
GLOBAL_TRANSITIONS = {"account/login/start", "account/logout"}
# 0.172.0 ClientRequest 가운데 모델 호출을 새로 시작하는 요청(응답이나 알림으로 새 턴이나 모델 출력이 온다).
# 감독이 계정을 바꾸는 동안 서버에 닿으면 그 호출이 바뀐 인증에 끊길 수 있다.
MODEL_REQUESTS = {"turn/start", "review/start", "thread/queue/start", "thread/compact/start", "thread/sample",
                  "thread/prediction/request", "thread/guardianReview", "thread/realtime/start"}
# 감독의 전환 표시가 사라졌는지 붙잡은 메시지가 있는 동안 다시 보는 간격(초).
SWITCH_CHECK_SECONDS = .05
# 주 루프가 할 일이 남은 동안 다시 보는 간격(초): 깨울 대화가 남아 있거나 그 대화의 resume 응답을 기다리는 동안과,
# 유휴 점검 한 번을 시작한 뒤 다음 점검을 시작할 때까지. 쉼 기준이 0초여도 바쁜 대화를 쉬지 않고 다시 묻지 않는다.
RECHECK_SECONDS = 1
WAKE_RETRY_SECONDS = 30
# macOS deletes $TMPDIR files nobody accessed for three days, while a terminal can stay open longer.
STATUS_TOUCH_SECONDS = 6 * 3600
SOURCE_REVISION = hashlib.sha256(b''.join(
    Path(__file__).with_name(name).read_bytes() for name in ('idle.py', 'unix_ws.py', 'base.py', 'plugin_hooks.py')
)).hexdigest()
DIFF_HEADER = re.compile(br'^\s*\{\s*"method"\s*:\s*"turn/diff/updated"\s*,\s*"params"\s*:\s*\{'
                         br'\s*"threadId"\s*:\s*"([\w.-]{1,128})"\s*,'
                         br'(?:\s*"turnId"\s*:\s*"[\w.-]{1,128}"\s*,)?\s*"diff"\s*:\s*"')
DIFF_END = re.compile(br'\s*\}\s*\}\s*\Z')
DIFF_VALUE = re.compile(br'"diff"\s*:\s*"')
# A routed diff message ends within this many bytes of its diff's closing quote.
DIFF_TAIL = 8192
# Other large server messages are routed from their first fields: events that need only their thread, and
# replies to the terminal's numbered requests.
LARGE_EVENT = re.compile(br'\s*\{\s*"method"\s*:\s*"(turn/started|turn/completed|item/started|item/completed)"'
                         br'\s*,\s*"params"\s*:\s*\{\s*"threadId"\s*:\s*"([\w.-]{1,128})"')
LARGE_RESULT = re.compile(br'\s*\{\s*"id"\s*:\s*(\d{1,18})\s*,\s*"result"\s*:\s*\{'
                          br'(?:\s*"thread"\s*:\s*\{\s*"id"\s*:\s*"([\w.-]{1,128})")?')


def diff_route(payload):
    header = DIFF_HEADER.match(payload)
    field = header or DIFF_VALUE.search(payload, 0, 4096)
    if not field:
        return None
    # A JSON string holds only escaped quotes, so the first unescaped quote after the opening one closes the
    # diff; looking for it only in the tail keeps a diff full of escaped quotes from costing a Python loop each.
    quote = payload.find(b'"', max(field.end(), len(payload) - DIFF_TAIL))
    while quote >= 0:
        escape = quote
        while escape > field.end() and payload[escape - 1] == 92:
            escape -= 1
        if (quote - escape) % 2 == 0:
            break
        quote = payload.find(b'"', quote + 1)
    if quote < 0:
        return None
    if header and DIFF_END.fullmatch(payload, quote + 1):
        return {'method': 'turn/diff/updated', 'params': {'threadId': header[1].decode()}}
    try:
        envelope = json.loads(payload[:field.end()] + payload[quote:])
    except ValueError:
        return None
    if (isinstance(envelope, dict) and 'id' not in envelope
            and envelope.get('method') == 'turn/diff/updated'
            and isinstance(envelope.get('params'), dict)
            and envelope['params'].get('diff') == ''):
        return routing(envelope, 'server')
    return None


def routing(message, side):
    """Keep only policy metadata alongside raw bytes, never decoded diff/output bodies."""
    route = {key: message[key] for key in ('id', 'method') if key in message}
    params = message.get('params') or {}
    fields = {'threadId', 'status', 'requestId'}
    if side == 'client' and message.get('method') in ('thread/start', 'thread/resume', 'thread/fork'):
        fields |= RESUME_FIELDS
    route['params'] = {key: params[key] for key in fields if key in params}
    if side == 'server':
        data = (message.get('error') or {}).get('data')
        if isinstance(data, dict) and data.get('reason') == 'serverShuttingDown':
            route['error'] = {'data': {'reason': 'serverShuttingDown'}}
        if message.get('method') == 'thread/settings/updated':
            settings = params.get('threadSettings') or {}
            route['params']['threadSettings'] = {k: settings[k] for k in RESUME_FIELDS if k in settings}
            route['params']['permissionsChanged'] = any(k in settings for k in ('sandboxPolicy', 'activePermissionProfile', 'permissions', 'sandbox'))
        if message.get('method') in ('thread/environment/connected', 'thread/environment/disconnected'):
            route['params']['environmentId'] = params.get('environmentId')
    if side == 'server' and message.get('method') in ('execCommandApproval', 'applyPatchApproval'):
        if params.get('conversationId'):
            route['params']['threadId'] = params['conversationId']
    for key in ('dynamicTools', 'selectedCapabilityRoots', 'environments', 'history'):
        if params.get(key) or key == 'environments' and params.get(key) is not None:
            route['params'][key] = True
    thread = params.get('thread')
    if thread:
        route['params']['thread'] = {key: thread[key] for key in
                                    ('id', 'parentThreadId', 'ephemeral') if key in thread}
    if 'result' in message:
        result = message['result']
        thread = result.get('thread') if isinstance(result, dict) else None
        route['result'] = {}
        if isinstance(result, dict) and result.get('reviewThreadId'):
            route['result']['reviewThreadId'] = result['reviewThreadId']
        if thread:
            route['result']['thread'] = {key: thread[key] for key in
                                        ('id', 'parentThreadId', 'ephemeral') if key in thread}
            if 'environments' in thread and isinstance(thread['environments'], list):
                route['result']['thread']['environments'] = [
                    item.get('environmentId', item.get('id')) if isinstance(item, dict) else
                    item if isinstance(item, str) else None for item in thread['environments']]
    return route


def invokes_mastery_tutor(item):
    if not isinstance(item, dict):
        return False
    if item.get('type') == 'skill':
        return item.get('name') == 'mastery-tutor'
    text = item.get('text')
    return (item.get('type') == 'text' and isinstance(text, str)
            and re.match(r'\s*\$mastery-tutor(?:\s|$)', text) is not None)


class IdleThreads:
    def __init__(self, request, delay, can_park=lambda: True, discovery_revision=lambda: 0,
                 held_changed=lambda: None):
        self.request, self.delay = request, delay
        self.can_park = can_park
        self.discovery_revision = discovery_revision
        self.held_changed = held_changed
        self.threads = {}
        self.sleeping = set()
        self.realtime = set()
        self.environments = defaultdict(set)
        self.inspecting = None
        self.child_counts = Counter()
        self.due = []
        self.scheduled = {}
        self.serial = 0

    def forget(self, thread_id):
        saved = self.threads.pop(thread_id, None)
        self.sleeping.discard(thread_id)
        self.realtime.discard(thread_id)
        self.environments.pop(thread_id, None)
        self.scheduled.pop(thread_id, None)
        if saved and saved["parent"]:
            parent = saved["parent"]
            self.child_counts[parent] -= 1
            if not self.child_counts[parent]:
                del self.child_counts[parent]
        if saved:
            self.held_changed()

    def track(self, result, params, now):
        thread = result["thread"]
        # A large reply is routed from its first fields without ephemeral; such a thread is kept loaded.
        ephemeral = thread.get("ephemeral", True)
        blocked = (ephemeral or params.get('environments') is not None or any(params.get(key) for key in
                   ("dynamicTools", "selectedCapabilityRoots", "environments", "history")))
        owner = thread['id']
        if isinstance(thread.get('environments'), list):
            self.environments[owner] = {item.get('environmentId', item.get('id')) if isinstance(item, dict) else item
                                        for item in thread['environments']}
        saved = self.threads.get(owner, {})
        params = {**saved.get('params', {}), **params}
        if saved.get('parent'):
            self.child_counts[saved['parent']] -= 1
            if not self.child_counts[saved['parent']]:
                del self.child_counts[saved['parent']]
        self.scheduled.pop(owner, None)
        self.sleeping.discard(owner)
        self.threads[thread["id"]] = {
            "ephemeral": ephemeral,
            "params": {key: value for key, value in params.items() if key in RESUME_FIELDS},
            "last_activity": now, "blocked": blocked or saved.get("blocked", False),
            "parent": thread.get("parentThreadId"),
        }
        parent = thread.get("parentThreadId")
        if parent:
            self.child_counts[parent] += 1
            self.preserve(parent)
        if self.child_counts[thread["id"]]:
            self.preserve(thread["id"])
        self.schedule(thread['id'], now + self.delay)
        if not saved:
            self.held_changed()

    def resume_params(self, owner):
        params = {key: value for key, value in self.threads[owner]["params"].items()
                  if key not in ('model', 'modelProvider')}
        if isinstance(params.get('config'), dict):
            params['config'] = {key: value for key, value in params['config'].items()
                                if key not in MODEL_OVERRIDES}
        return {**params, 'threadId': owner, 'excludeTurns': True}

    def schedule(self, owner, due, *, earlier=False):
        if owner not in self.threads or self.threads[owner]['blocked']:
            self.scheduled.pop(owner, None)
            return
        entry = self.scheduled.get(owner)
        if entry is None or earlier and due < entry[0]:
            self.serial += 1
            self.scheduled[owner] = (due, self.serial)
            heapq.heappush(self.due, (due, self.serial, owner))
        if len(self.due) > 2 * len(self.scheduled) + 32:
            self.due = [(*entry, key) for key, entry in self.scheduled.items()]
            heapq.heapify(self.due)

    def next_due(self):
        while self.due:
            when, serial, owner = self.due[0]
            if self.scheduled.get(owner) == (when, serial):
                return when
            heapq.heappop(self.due)
        return math.inf

    def candidates(self, now):
        while self.due and self.due[0][0] <= now:
            due, serial, owner = heapq.heappop(self.due)
            if self.scheduled.get(owner) != (due, serial):
                continue
            del self.scheduled[owner]
            saved = self.threads.get(owner)
            if not saved or saved['blocked'] or owner in self.realtime or owner in self.sleeping and not saved['parent']:
                continue
            next_due = saved['last_activity'] + self.delay
            self.schedule(owner, next_due if next_due > now else now + max(.001, self.delay))
            if next_due <= now:
                yield owner, saved

    def preserve(self, thread_id):
        if thread_id in self.threads:
            self.threads[thread_id]["blocked"] = True
            self.scheduled.pop(thread_id, None)

    def touch(self, thread_id, now):
        if thread_id in self.threads:
            self.threads[thread_id]["last_activity"] = now
            self.schedule(thread_id, now + self.delay)

    def park(self, now):
        checks = self.inspect(now)
        result = None
        try:
            while True:
                method, params = checks.send(result)
                try:
                    result = self.request(method, params)
                except Exception as error:
                    checks.throw(error)
        except StopIteration:
            pass
        finally:
            checks.close()

    def inspect(self, now):
        cache = {}
        work = deque((owner, self.inspect_candidates(now, ((owner, saved),), cache), None)
                     for owner, saved in self.candidates(now))
        try:
            while work:
                owner, checks, reply = work.popleft()
                self.inspecting = owner
                until = time.monotonic() + 2
                try:
                    while True:
                        step = checks.send(reply)
                        try:
                            reply = yield step
                        except Exception as error:
                            checks.throw(error)
                            raise
                        if work and time.monotonic() >= until:
                            work.append((owner, checks, reply))
                            break
                except StopIteration:
                    continue
                finally:
                    if not work or work[-1][1] is not checks:
                        checks.close()
        finally:
            for owner, checks, _ in work:
                checks.close()
                if owner in self.threads:
                    self.schedule(owner, now, earlier=True)
            self.inspecting = None

    def inspect_candidates(self, now, candidates, cache):
        started = time.monotonic()
        for thread_id, saved in candidates:
            if self.threads.get(thread_id) is not saved:
                continue
            activity = saved['last_activity']
            revision = self.discovery_revision()
            if cache.get('revision') != revision:
                cache.clear()
                cache['revision'] = revision
            was_sleeping = thread_id in self.sleeping
            if (saved["blocked"] or self.environments.get(thread_id) or (was_sleeping and not saved["parent"])
                    or now - saved["last_activity"] < self.delay):
                continue
            self.inspecting = thread_id
            if not self.can_park():
                self.schedule(thread_id, now + 1, earlier=True)
                continue
            # 이 대화만 보는 확인을 서버 전체 그래프보다 먼저 한다. 바쁘거나 이미 내려간 대화는 여기서 미룬다.
            params = {"threadId": thread_id}
            thread = (yield "thread/read", params)["thread"]
            if thread["status"]["type"] != "idle" or thread["ephemeral"]:
                self.touch(thread_id, now + (time.monotonic() - started))
                continue
            terminals = yield "thread/backgroundTerminals/list", params
            if terminals["data"]:
                self.touch(thread_id, now + (time.monotonic() - started))
                continue
            goal = (yield "thread/goal/get", params)["goal"]
            if goal and goal["status"] != "complete":
                self.touch(thread_id, now + (time.monotonic() - started))
                continue
            queued = yield "thread/queue/list", params
            if queued["data"]:
                self.touch(thread_id, now + (time.monotonic() - started))
                continue
            turns = yield "thread/turns/list", {
                **params, "limit": 1, "sortDirection": "desc", "itemsView": "notLoaded",
            }
            if not turns["data"]:
                self.touch(thread_id, now + (time.monotonic() - started))
                continue
            # root runtime은 내려간 자식의 mailbox·environment도 소유한다 (0.169.0).
            children = yield "thread/list", {"parentThreadId": thread_id, "limit": 1}
            if children["data"]:
                saved["blocked"] = True
                continue
            # 영속 목록에 없는 ephemeral 자식도 보존한다.
            ancestors = cache.get('ancestors')
            if ancestors is None:
                ancestors, parents = set(), {}
                cursor = catalog_cursor = None
                cursors = set()
                catalog_done = False
                while True:
                    loaded = yield 'thread/loaded/list', {'cursor': cursor}
                    if len(loaded['data']) > 1 and not catalog_done:
                        # A current page of persisted metadata covers ordinary terminals in one RPC.
                        # Ephemeral and older threads still need their live ancestry checked.
                        for offset in range(0, len(loaded['data']), 100):
                            page = yield 'thread/list', {'limit': min(100, len(loaded['data']) - offset),
                                                         'sortKey': 'updated_at', 'cursor': catalog_cursor}
                            for item in page['data']:
                                parents[item['id']] = item.get('parentThreadId')
                            catalog_cursor = page.get('nextCursor')
                            if not catalog_cursor:
                                catalog_done = True
                                break
                    for other_id in loaded['data']:
                        seen = {other_id}
                        while other_id:
                            if other_id not in parents:
                                other = (yield 'thread/read', {'threadId': other_id})['thread']
                                parents[other_id] = other.get('parentThreadId')
                            other_id = parents[other_id]
                            if not other_id or other_id in seen or other_id in ancestors:
                                break
                            ancestors.add(other_id)
                            seen.add(other_id)
                    cursor = loaded.get('nextCursor')
                    if not cursor:
                        break
                    if not isinstance(cursor, str) or cursor in cursors:
                        return  # An incomplete graph cannot establish that parking is safe.
                    cursors.add(cursor)
                cache['ancestors'] = ancestors
            if thread_id in ancestors:
                saved["blocked"] = True
                continue
            if not self.can_park() or revision != self.discovery_revision():
                self.schedule(thread_id, now + 1, earlier=True)
                continue
            if (self.threads.get(thread_id) is not saved or saved['blocked'] or self.environments.get(thread_id) or thread_id in self.realtime
                    or saved['last_activity'] != activity):
                continue
            # thread/closed 종료 알림보다 먼저 표시한다. TUI는 이 알림을 받으면 종료한다.
            self.sleeping.add(thread_id)
            try:
                yield "thread/unsubscribe", params
                if saved['last_activity'] == activity:
                    self.touch(thread_id, now + (time.monotonic() - started))
            except Exception:
                if not was_sleeping:
                    self.sleeping.discard(thread_id)
                raise

    def wake(self, thread_id, now):
        steps = self.wake_steps(thread_id, now)
        result = None
        try:
            while True:
                method, params = steps.send(result)
                result = self.request(method, params)
        except StopIteration:
            pass
        finally:
            steps.close()

    def wake_steps(self, thread_id, now):
        if thread_id in self.sleeping:
            parent = self.threads[thread_id]["parent"]
            if parent in self.threads:
                yield from self.wake_steps(parent, now)
            yield "thread/resume", self.resume_params(thread_id)
            self.sleeping.discard(thread_id)
        self.touch(thread_id, now)


class ClientSocket(UnixWebSocket):
    # 공식 TUI의 remote WebSocket 한도와 같다 (0.169.0 remote.rs).
    message_limit = 128 << 20

    def __init__(self, connection, owner_watch=None):
        self.socket, self.lock = connection, threading.Lock()
        prepare_stream(connection)
        header, self.buffer = read_handshake(connection, owner_watch=owner_watch)
        try:
            headers = {name.lower().strip(): value.strip() for name, value in
                       (line.split(':', 1) for line in header.decode('ascii').split('\r\n')[1:]
                        if ':' in line)}
            key = headers.get('sec-websocket-key', '')
            if len(base64.b64decode(key, validate=True)) != 16:
                raise ValueError('Invalid WebSocket key')
        except ValueError as error:
            raise OSError('Invalid local TUI handshake') from error
        accepted = base64.b64encode(hashlib.sha1(
            (key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()
        ).digest()).decode()
        connection.sendall(("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n"
                            "Connection: Upgrade\r\nSec-WebSocket-Accept: " + accepted + "\r\n\r\n").encode())
        connection.settimeout(None)

    def frame(self, opcode, data):
        length = len(data)
        if length < 126:
            header = bytes([0x80 | opcode, length])
        elif length < 65536:
            header = bytes([0x80 | opcode, 126]) + struct.pack("!H", length)
        else:
            header = bytes([0x80 | opcode, 127]) + struct.pack("!Q", length)
        return (header + data,) if length <= SINGLE_WRITE else (header, data)


class ForwardQueue(queue.Queue):
    """Bound retained payloads without ever blocking the RPC reader."""

    # The byte budget bounds memory; the count only guards against empty frames. Notifications of a few
    # hundred bytes reach 4,096 in about 14 seconds while a terminal does not read (measured 2026-12-01).
    max_items = 1 << 16

    def __init__(self, max_bytes):
        super().__init__()
        self.max_bytes = max_bytes
        self.queued_bytes = 0

    def _put(self, event):
        size = len(event[1]) if event[1] is not None else 0
        if event[1] is not None and (self.queued_bytes + size > self.max_bytes or len(self.queue) >= self.max_items):
            raise queue.Full
        self.queued_bytes += size
        super()._put(event)

    def _get(self):
        event = super()._get()
        self.queued_bytes -= len(event[1]) if event[1] is not None else 0
        return event


class WakeSchedule(dict):
    def __init__(self, changed):
        super().__init__()
        self.changed = changed

    def __setitem__(self, key, value):
        super().__setitem__(key, value)
        self.changed()


class MaintenanceReply(queue.SimpleQueue):
    def __init__(self, owner):
        self.owner = owner

    def put(self, response, block=True, timeout=None):
        super().put(response)
        self.owner.wake_dirty = True

    put_nowait = put


class Proxy:
    request_limit = 4096
    request_byte_limit = 256 << 20

    def __init__(self, client, upstream, delay, gate, opened=lambda _thread_id: None, plugin_hooks=None,
                 held_changed=lambda _threads: None):
        self.client, self.upstream = client, upstream
        self.gate = gate
        self.opened = opened
        self.held_changed = held_changed
        self.plugin_hooks = plugin_hooks if plugin_hooks is not None else PluginHooks(gate.parent)
        self.held = deque()
        self.held_bytes = 0
        self.held_since = 0
        self.upstream.message_limit = ClientSocket.message_limit
        # 수신 스레드 둘과 주 루프는 프록시 상태(붙잡은 메시지, 응답 대기, 유휴 추적 등)를 이 잠금 아래에서만 읽고 쓴다.
        # 수신 스레드는 메시지를 잠금 아래에서 바로 전달하고, 주 루프는 maintenance_due()가 정한 시각까지 잠들었다가
        # 그 시각이나 request_maintenance()에 깨어 내부 응답, 예약한 점검, 붙잡은 메시지를 맡는다.
        self.state_lock = threading.Lock()
        # run()이 만드는 연결 한 쌍의 보내는 쪽. 한 바이트를 쓰면 주 루프가 깬다.
        self.bell = None
        # 주 루프가 다음에 깨기로 한 시각(time.monotonic).
        self.planned_maintenance = 0
        self.reader_ended = False
        # 유휴 점검(inspect_threads)을 새로 시작해도 되는 가장 이른 시각.
        self.next_inspection = 0
        self.failure = None
        self.pending = {}
        self.client_requests = {}
        self.server_requests = {}
        self.request_sizes = {}
        self.cancelled_requests = set()
        self.request_bytes = 0
        self.discoveries = {}
        self.discovery_revision = 0
        self.wake_dirty = True
        self.wakeups = WakeSchedule(self.wake_changed)
        self.next_wake_check = 0
        self.wake_requests = WakeSchedule(self.wake_changed)
        self.deferred = defaultdict(deque)
        self.deferred_count = self.deferred_bytes = 0
        self.resuming = set()
        self.explicit_resumes = {}
        self.external_roots = {}
        self.request_owners = {}
        self.owner_counts = Counter()
        self.global_transitions = {}
        self.early_closes = {}
        self.uncertain_unsubscribes = {}
        self.unsubscribe_waiters = {}
        self.wake_retry_limits = {}
        self.retried_timeouts = set()
        self.check_params = {}
        self.writers = {}
        self.stopped = threading.Event()
        self.stop_lock = threading.Lock()
        self.idle = IdleThreads(self.request, delay, self.can_park, lambda: self.discovery_revision,
                                self.report_held_threads)
        self.initialized = False
        self.drain_reported = False
        self.prefix = "idle-" + os.urandom(16).hex() + "-"
        self.serial = 0
        self.checks = None
        self.check_id = None
        self.check_deadline = 0

    def can_park(self):
        owner = self.idle.inspecting
        now = time.monotonic()
        self.global_transitions = {key: until for key, until in self.global_transitions.items()
                                   if until > now}
        return (owner not in self.wakeups and owner not in self.wake_requests and owner not in self.resuming
                and owner not in self.discoveries and not self.owner_counts[owner] and not self.global_transitions)

    def request(self, method, params):
        if self.stopped.is_set():
            raise UsageUnavailable("Proxy connection ended")
        self.serial += 1
        request_id = self.prefix + str(self.serial)
        response = queue.SimpleQueue()
        self.pending[request_id] = response
        try:
            self.send('server', json.dumps({"id": request_id, "method": method, "params": params}).encode())
            deadline = time.monotonic() + 30
            while True:
                try:
                    message = response.get(timeout=max(.01, deadline - time.monotonic()))
                except queue.Empty as error:
                    raise UsageUnavailable("Idle resource request timed out") from error
                if "error" not in message:
                    break
                closing = "is closing; retry" in message["error"].get("message", "")
                if method != "thread/resume" or not closing or time.monotonic() >= deadline:
                    raise UsageUnavailable("Idle resource request failed: " + method)
                time.sleep(.1)
                self.send('server', json.dumps({"id": request_id, "method": method, "params": params}).encode())
            return message["result"]
        finally:
            self.pending.pop(request_id, None)

    def read(self, side, transport):
        try:
            for payload in transport.messages():
                self.receive(side, payload)
                del payload
        except (OSError, EOFError, ValueError):
            pass
        finally:
            self.reader_ended = True
            self.request_maintenance()

    def receive(self, side, payload):
        if side == 'server' and len(payload) >= 65536:
            route = diff_route(payload)
            with self.state_lock:
                route = route or self.large_route(payload)
                if route and not (route.get('method') == 'turn/completed' and
                                  (b'usageLimitExceeded' in payload or b'Missing bearer or basic authentication' in payload)):
                    self.forward(side, payload, self.with_owner(route, side))
                    return
        message = json.loads(payload)
        if side == 'server' and message.get('method') == 'turn/completed':
            turn = (message.get('params') or {}).get('turn') or {}
            if needs_account_check(turn):
                # The server sends this to the terminal's subscribers; the supervisor may have released its own
                # subscription to the thread, so it learns of the limit only from here. The lock file can wait on
                # the supervisor, so this runs outside the proxy state lock and holds up only this reader.
                try:
                    request_usage(RUNTIME, coalesce=True)
                except (OSError, UsageUnavailable):
                    pass  # The periodic lookup still sees the limit, and the failure goes to the terminal.
        with self.state_lock:
            request_id = message.get('id')
            target = self.pending.get(request_id)
            if side == 'server' and 'method' not in message and (
                    target is not None or isinstance(request_id, str) and request_id.startswith(self.prefix)):
                data = (message.get('error') or {}).get('data')
                if isinstance(data, dict) and data.get('reason') == 'serverShuttingDown' and not self.drain_reported:
                    self.report_drain()
                owner = self.uncertain_unsubscribes.pop(request_id, None)
                if owner is not None:
                    early = self.early_closes.pop(owner, None)
                    if 'error' in message:
                        self.idle.sleeping.discard(owner)
                        if early:
                            self.forward(*early)
                elif target is not None and target.empty():
                    target.put_nowait(message)
                    self.next_wake_check = 0
                # 주 루프가 이 응답을 처리하거나, 끝난 unsubscribe 뒤에 미뤄 둔 입력을 보낸다.
                self.request_maintenance()
                return
            params = message.get("params") or {}
            if (side == 'client' and message.get('method') == 'turn/start'
                    and any(invokes_mastery_tutor(item) for item in params.get('input') or ())):
                model, effort = 'gpt-6.2-sol', 'high'
                params.update(model=model, effort=effort)
                # Codex gives the active collaboration mode precedence over the turn-level fields.
                settings = (params.get('collaborationMode') or {}).get('settings')
                if isinstance(settings, dict):
                    settings.update(model=model, reasoning_effort=effort)
                payload = json.dumps(message, ensure_ascii=False, separators=(',', ':')).encode()
            thread_id = params.get("threadId") or (params.get("thread") or {}).get("id")
            if side == 'server' and message.get('method') == 'thread/closed' and thread_id in self.idle.sleeping:
                if (getattr(self, 'check_method', None) == 'thread/unsubscribe'
                        and self.check_params.get('threadId') == thread_id
                        or thread_id in self.uncertain_unsubscribes.values()):
                    self.early_closes[thread_id] = (side, payload, routing(message, side))
                    return
                if not (self.idle.threads.get(thread_id) or {}).get('parent'):
                    return
            if (side == "server" and thread_id in self.idle.sleeping
                    and (message.get("method") == "thread/started" or
                         message.get("method") == "thread/status/changed" and
                         params["status"]["type"] == "notLoaded")):
                return
            route = routing(message, side)
            if side == 'server' and message.get('method') == 'hook/completed' and params.get('turnId'):
                try:
                    hook = self.plugin_hooks.completion(params.get('run') or {})
                except OSError:
                    hook = None  # A cache can be replaced again while inspecting the failure.
                if hook is not None:
                    route['plugin_hook'] = hook
                    route['params']['turnId'] = params['turnId']
            if side == 'server' and 'error' in message:
                request = self.client_requests.get(request_id)
                if request and request[0] == 'thread/backgroundTerminals/list':
                    owner = request[1].get('threadId')
                    if owner in self.idle.sleeping and message['error'].get('message') == f'thread not found: {owner}':
                        # The daemon only lists terminals on live runtimes. A parked, unloaded
                        # runtime cannot own background processes.
                        message = {'id': request_id, 'result': {'data': [], 'nextCursor': None}}
                        route, payload = routing(message, side), json.dumps(message).encode()
            self.forward(side, payload, self.with_owner(route, side))

    def forward(self, side, payload, route):
        """상태 잠금 아래에서 메시지 하나를 전달한다. 전달이 실패하면 두 연결을 닫고 run()이 같은 오류를 낸다."""
        if self.stopped.is_set():
            return
        try:
            if side == "client":
                self.admit_client(route, payload)
            else:
                self.forward_server(route, payload)
            if self.wakeups:
                self.inspect_idle()
            if self.maintenance_due() < self.planned_maintenance:
                self.request_maintenance()
        except Exception as error:
            self.failure = error
            self.close()
            raise

    def with_owner(self, route, side):
        """A reply carries the thread of the request it answers."""
        if 'method' not in route and 'id' in route:
            owner = self.request_owners.get(('client' if side == 'server' else 'server', route['id']))
            if owner:
                route['params']['threadId'] = owner
        return route

    def large_route(self, payload):
        event = LARGE_EVENT.match(payload)
        if event:
            return {'method': event[1].decode(), 'params': {'threadId': event[2].decode()}}
        reply = LARGE_RESULT.match(payload)
        if not reply:
            return None
        request = self.client_requests.get(int(reply[1]))
        if not reply[2] and request and request[0] in ('thread/start', 'thread/resume', 'thread/fork'):
            return None
        route = {'id': int(reply[1]), 'params': {}, 'result': {}}
        if reply[2]:
            route['result']['thread'] = {'id': reply[2].decode()}
        return route

    def run(self, stop=None):
        """수신 스레드 하나가 끝나거나 stop(serve()의 kqueue)을 읽을 수 있게 될 때까지 두 연결을 중계한다."""
        writers, readers = [], []
        ringing, self.bell = socket.socketpair()
        waiting = None
        try:
            self.bell.setblocking(False)
            waiting = selectors.DefaultSelector()
            waiting.register(ringing, selectors.EVENT_READ)
            if stop is not None:
                waiting.register(stop, selectors.EVENT_READ)
            self.relay(stop, waiting, ringing, writers, readers)
        finally:
            try:
                if waiting is not None:
                    waiting.close()
            finally:
                try:
                    ringing.close()
                finally:
                    self.bell.close()

    def relay(self, stop, waiting, ringing, writers, readers):
        try:
            try:
                for side, transport in (('client', self.client), ('server', self.upstream)):
                    outgoing = ForwardQueue(self.request_byte_limit // 2)
                    self.writers[side] = outgoing
                    writer = threading.Thread(target=self.write_messages, args=(outgoing, transport), daemon=True)
                    writer.start()
                    writers.append(writer)
                for side, transport in (('client', self.client), ('server', self.upstream)):
                    reader = threading.Thread(target=self.read, args=(side, transport), daemon=True)
                    reader.start()
                    readers.append(reader)
            except RuntimeError as error:
                raise OSError('Could not start proxy workers') from error
            while True:
                with self.state_lock:
                    if self.held:
                        self.release_held()
                    due = self.maintenance_due()
                    wake_at = min(due, time.monotonic() + SWITCH_CHECK_SECONDS) if self.held else due
                    self.planned_maintenance = wake_at
                timeout = None if wake_at == math.inf else max(0, wake_at - time.monotonic())
                ready = [key.fileobj for key, _ in waiting.select(timeout)]
                if stop in ready or self.stopped.is_set() and self.failure is None:
                    break
                if ringing in ready:
                    ringing.recv(4096)
                if self.reader_ended:
                    # A reader ended: the peer closed, or forwarding failed and closed both connections.
                    if self.failure is not None:
                        raise self.failure
                    if not self.stopped.is_set():
                        deadline = time.monotonic() + 2
                        for outgoing in self.writers.values():
                            with outgoing.all_tasks_done:
                                outgoing.all_tasks_done.wait_for(lambda: not outgoing.unfinished_tasks,
                                    timeout=max(0, deadline - time.monotonic()))
                    break
                if ringing in ready or time.monotonic() >= due:
                    with self.state_lock:
                        self.inspect_idle()
        finally:
            try:
                with self.state_lock:
                    self.cancel_inspection()
            finally:
                self.close()
                for reader in readers:
                    reader.join(timeout=2)
                for outgoing in list(self.writers.values())[:len(writers)]:
                    outgoing.put((None, None))
                for writer in writers:
                    writer.join(timeout=2)
                self.writers.clear()

    def request_maintenance(self):
        """주 루프를 깨워 다음 점검 시각을 다시 정하고 inspect_idle()을 부르게 한다. run() 밖에서는 할 일이 없다."""
        if self.bell is None:
            return
        try:
            self.bell.send(b'\0')
        except OSError:
            pass  # 앞선 깨움이 아직 남아 버퍼가 찼거나(BlockingIOError) run()이 끝나 닫혔다.

    def send(self, side, payload):
        transport = self.upstream if side == 'server' else self.client
        outgoing = self.writers.get(side)
        if outgoing is None:
            transport.send(payload)
            return
        # 송신 스레드가 쉬고 있으면 부른 스레드가 바로 쓴다. 자리가 없어 넘긴 메시지가 남아 있는 동안에는 뒤 메시지도
        # 송신 스레드 뒤에 줄을 세워 순서를 지킨다.
        if not outgoing.unfinished_tasks:
            try:
                transport.send_now(payload)
                return
            except BlockingIOError:
                pass
            except (OSError, ValueError):
                # 송신 스레드가 쓰다 실패했을 때처럼 두 연결을 닫는다. 이미 닫힌 소켓은 ValueError를 낸다.
                self.close()
                return
        try:
            outgoing.put_nowait((side, payload))
        except queue.Full as error:
            raise OSError('Proxy output buffer is full') from error

    def write_messages(self, outgoing, transport):
        try:
            while True:
                _, payload = outgoing.get()
                try:
                    if payload is None:
                        return
                    transport.send(payload)
                finally:
                    outgoing.task_done()
                del payload
        except (OSError, EOFError, ValueError):
            self.close()

    def maintenance_due(self):
        """inspect_idle()에 할 일이 생기는 가장 이른 time.monotonic() 시각. 정해진 일이 없으면 math.inf다.

        주 루프는 이 시각이나 request_maintenance()로 깨운 때에만 inspect_idle()을 부른다. inspect_idle()과
        advance_wakes()가 시각에 따라 하는 일을 더하거나 바꾸면 그 시각을 여기에도 넣는다. 빠지면 그 일은 다른 일로
        깰 때까지 일어나지 않는다."""
        due = list(self.explicit_resumes.values())
        for owner, deadline in self.unsubscribe_waiters.items():
            due.append(deadline if self.unsubscribing(owner) else 0)
        if self.wakeups or self.wake_requests:
            # 깨울 대화는 다른 resume이나 unsubscribe가 끝나기를 기다릴 수 있어 남아 있는 동안 다시 본다. resume 응답은
            # 주 루프를 깨우므로 따로 넣지 않는다.
            due.append(time.monotonic() + RECHECK_SECONDS)
            if self.next_wake_check:
                due.append(self.next_wake_check)
        if self.check_id is not None:
            due.append(self.check_deadline)
        elif self.checks is None and self.initialized:
            discoveries = [0 if retry_at is None else retry_at for retry_at in self.discoveries.values()]
            due.append(max(self.next_inspection, min([self.idle.next_due(), *discoveries])))
        return min(due, default=math.inf)

    def inspect_idle(self):
        now = time.monotonic()
        # An explicit resume belongs to the TUI. Its real response resolves it; after a
        # prolonged transport stall, let the TUI reconnect rather than inventing a rejection.
        if any(now >= deadline for deadline in self.explicit_resumes.values()):
            raise OSError('No response to the terminal resume request')
        for owner, deadline in list(self.unsubscribe_waiters.items()):
            if not self.unsubscribing(owner):
                self.unsubscribe_waiters.pop(owner)
                self.flush_deferred(owner)
            elif now >= deadline:
                self.unsubscribe_waiters.pop(owner)
                self.flush_deferred(owner, failed=True)
                raise OSError('Subscription order is unknown; reconnect to resume the thread')
        if self.wakeups or self.wake_requests:
            self.advance_wakes(now)
        if self.checks is None:
            if not self.initialized:
                return
            self.checks = self.inspect_threads(now)
            self.next_inspection = now + RECHECK_SECONDS
        result = None
        if self.check_id is not None:
            try:
                response = self.pending[self.check_id].get_nowait()
            except queue.Empty:
                if now >= self.check_deadline:
                    self.idle.touch(self.idle.inspecting, now)
                    if self.check_method == 'thread/unsubscribe':
                        if len(self.uncertain_unsubscribes) >= self.request_limit:
                            raise OSError('Too many unresolved unsubscribe responses')
                        self.uncertain_unsubscribes[self.check_id] = self.check_params['threadId']
                    self.cancel_inspection()
                return
            self.pending.pop(self.check_id)
            self.check_id = None
            if (self.check_method == 'thread/goal/get' and
                    response.get('error', {}).get('message') == 'goals feature is disabled'):
                response = {'result': {'goal': None}}
            if 'error' in response:
                early = self.early_closes.pop(self.check_params.get('threadId'), None)
                self.cancel_inspection(UsageUnavailable('Idle resource request failed'))
                if early:
                    self.forward_server(early[2], early[1])
                return
            result = response['result']
            self.early_closes.pop(self.check_params.get('threadId'), None)
            self.check_method = None
        try:
            method, params = self.checks.send(result)
        except StopIteration:
            self.checks = None
            return
        self.check_params = params
        self.check_method = method
        self.check_deadline = now + 30
        self.check_id = self.begin_request(method, params)

    def begin_request(self, method, params):
        if self.stopped.is_set():
            raise UsageUnavailable("Proxy connection ended")
        self.serial += 1
        request_id = self.prefix + str(self.serial)
        self.pending[request_id] = MaintenanceReply(self) if method == 'thread/resume' else queue.SimpleQueue()
        try:
            self.send('server', json.dumps({'id': request_id, 'method': method, 'params': params}).encode())
        except BaseException:
            self.pending.pop(request_id, None)
            raise
        return request_id

    def wake_target(self, owner):
        """A sleeping ancestor resumes before its child. Independent roots can resume concurrently."""
        target = None
        thread = owner
        seen = set()
        while thread in self.idle.threads:
            if thread in seen:
                raise OSError('Invalid thread ancestry')
            seen.add(thread)
            if thread in self.idle.sleeping or thread in self.wake_requests:
                target = thread
            thread = self.idle.threads[thread]['parent']
        return target

    def wake_changed(self):
        self.wake_dirty = True

    def advance_wakes(self, now):
        if now < self.next_wake_check and not self.wake_dirty:
            return
        self.wake_dirty = False
        for target, (request_id, deadline) in list(self.wake_requests.items()):
            timed_out = False
            try:
                response = self.pending[request_id].get_nowait()
            except queue.Empty:
                if now < deadline:
                    continue
                timed_out = True
                response = {'error': {}}
            owners = ([owner for owner in self.wakeups if self.wake_target(owner) == target]
                      if 'error' in response else ())
            self.wake_requests.pop(target)
            self.pending.pop(request_id)
            if 'error' not in response:
                self.idle.sleeping.discard(target)
                self.wake_retry_limits.pop(target, None)
                self.retried_timeouts.discard(target)
                self.clear_uncertain_unsubscribe(target)
                self.idle.touch(target, now)
                continue
            detail = response['error'].get('message', '')
            gone = detail in (f'thread not found: {target}', f'no rollout found for thread id {target}',
                              'thread no longer available')
            # 닫히는 중인 서버에 같은 resume을 쌓지 않도록 간격을 0.1초부터 두 배씩 늘린다(지금까지 기다린 시간 + 0.1초).
            # 다음 재시도가 재시도 창을 넘으면 그 resume은 이미 지난 기한으로 나가므로 지금 그만둔다.
            limit = self.wake_retry_limits.get(target, now)
            retry_at = now + (now - (limit - WAKE_RETRY_SECONDS)) + .1
            retry_closing = 'is closing; retry' in detail and retry_at < limit
            retry_timeout = timed_out and target not in self.retried_timeouts
            if retry_timeout:
                self.retried_timeouts.add(target)
            elif not retry_closing:
                self.retried_timeouts.discard(target)
            for owner in owners:
                if retry_closing:
                    self.wakeups[owner] = retry_at
                    continue
                if retry_timeout:
                    self.wakeups[owner] = now + 5
                else:
                    self.wakeups.pop(owner, None)
                self.flush_deferred(owner, failed=True)
            if not retry_closing:
                self.wake_retry_limits.pop(target, None)
            if gone:
                self.idle.forget(target)

        for owner, due in list(self.wakeups.items()):
            if now < due:
                continue
            target = self.wake_target(owner)
            if target is None:
                self.wakeups.pop(owner)
                self.flush_deferred(owner)
            elif target not in self.wake_requests and target not in self.resuming and not self.unsubscribing(target):
                params = self.idle.resume_params(target)
                end = self.wake_retry_limits.setdefault(target, now + WAKE_RETRY_SECONDS)
                self.wake_requests[target] = self.begin_request('thread/resume', params), end
        future = [due for due in self.wakeups.values() if due > now]
        future.extend(end for _, end in self.wake_requests.values())
        self.next_wake_check = min(future, default=0)

    def inspect_threads(self, now):
        for thread_id, retry_at in list(self.discoveries.items()):
            if thread_id in self.idle.threads:
                self.discoveries.pop(thread_id)
                continue
            if retry_at is not None and now < retry_at:
                continue
            self.discoveries.pop(thread_id)
            pending = now + 5
            self.discoveries[thread_id] = pending
            try:
                thread = (yield 'thread/read', {'threadId': thread_id})['thread']
            except (GeneratorExit, UsageUnavailable):
                if self.discoveries.get(thread_id) == pending:
                    self.discoveries[thread_id] = time.monotonic() + 5
                raise
            if self.discoveries.get(thread_id) != pending:
                break
            self.discoveries.pop(thread_id)
            parent = thread.get('parentThreadId')
            if parent and not self.owns(parent):
                self.release_foreign(thread_id)
            elif parent and thread_id not in self.idle.threads:
                self.idle.track({'thread': thread}, {}, time.monotonic())
            elif not parent:
                if len(self.external_roots) >= self.request_limit:
                    self.external_roots.pop(next(iter(self.external_roots)))
                self.external_roots[thread_id] = time.monotonic() + 300
            break
        yield from self.idle.inspect(now)

    def cancel_inspection(self, error=None):
        if self.checks is not None:
            if error is not None:
                self.idle.touch(self.idle.inspecting, time.monotonic())
                try:
                    self.checks.throw(error)
                except (UsageUnavailable, StopIteration):
                    pass
            self.checks.close()
            self.checks = None
        unresolved = set(self.uncertain_unsubscribes.values())
        self.early_closes = {key: value for key, value in self.early_closes.items() if key in unresolved}
        self.check_method = None
        if self.check_id is not None:
            self.pending.pop(self.check_id, None)
            self.check_id = None

    def flush_deferred(self, thread_id, failed=False):
        for payload, message in self.deferred.pop(thread_id, ()):
            self.deferred_count -= 1
            self.deferred_bytes -= len(payload)
            if failed:
                if 'id' not in message:
                    continue
                self.send('client', json.dumps({'id': message['id'], 'error': {
                    'code': -32600, 'message': 'Could not resume the idle thread. Retry submission.',
                }}).encode())
            else:
                self.admit_client(message, payload)

    def close(self):
        with self.stop_lock:
            if self.stopped.is_set():
                return
            self.stopped.set()
        self.request_maintenance()
        for transport in (self.client, self.upstream):
            try:
                transport.close()
            except OSError:
                pass
        for response in list(self.pending.values()):
            response.put_nowait({'error': {'message': 'Proxy connection ended'}})

    def unsubscribing(self, owner):
        return (self.check_id is not None and self.check_method == 'thread/unsubscribe'
                and self.check_params.get('threadId') == owner
                or owner in self.uncertain_unsubscribes.values()
                or any(method == 'thread/unsubscribe' and params.get('threadId') == owner
                       for method, params in self.client_requests.values()))

    def admit_client(self, message, payload):
        """감독이 계정을 바꾸는 동안 온 모델 호출 요청과 그 뒤의 터미널 메시지는 받은 순서대로 붙잡는다."""
        if not self.held:
            if message.get('method') not in MODEL_REQUESTS or not is_switching_accounts(self.gate):
                self.forward_client(message, payload)
                return
            self.held_since = time.monotonic()
            # 주 루프가 표시를 SWITCH_CHECK_SECONDS마다 다시 보도록 깨운다.
            self.request_maintenance()
        if len(self.held) >= self.request_limit or self.held_bytes + len(payload) > self.request_byte_limit:
            raise OSError('Too many requests awaiting account switch')
        self.held.append((message, payload))
        self.held_bytes += len(payload)

    def release_held(self):
        if time.monotonic() - self.held_since < SWITCH_HOLD_SECONDS and is_switching_accounts(self.gate):
            return
        held, self.held = self.held, deque()
        self.held_bytes = 0
        for message, payload in held:
            self.forward_client(message, payload)

    def forward_client(self, message, payload):
        method, params = message.get("method"), message.get("params") or {}
        thread_id = params.get("threadId")
        if not method and self.discard_cancelled('server', message.get('id')):
            return
        if method == "initialized":
            self.initialized = True
        if method and thread_id and method != 'thread/unarchive':
            if method not in READ_METHODS or thread_id in self.deferred or thread_id in self.resuming:
                if method not in READ_METHODS:
                    self.idle.touch(thread_id, time.monotonic())
                needs_wake = (thread_id in self.idle.sleeping
                              and method not in ('thread/resume', 'thread/unsubscribe'))
                waiting = self.unsubscribing(thread_id)
                if waiting or needs_wake or thread_id in self.wakeups or thread_id in self.resuming:
                    if (self.deferred_count >= self.request_limit
                            or self.deferred_bytes + len(payload) > self.request_byte_limit):
                        raise OSError('Too many requests awaiting resume')
                    self.deferred[thread_id].append((payload, message))
                    self.deferred_count += 1
                    self.deferred_bytes += len(payload)
                    if waiting:
                        self.unsubscribe_waiters.setdefault(thread_id, time.monotonic() + 30)
                    elif needs_wake and thread_id not in self.resuming:
                        self.wakeups.setdefault(thread_id, 0)
                        self.next_wake_check = 0
                    return
                if method == 'thread/resume' and thread_id in self.idle.sleeping:
                    self.resuming.add(thread_id)
                    self.explicit_resumes[thread_id] = time.monotonic() + 120
        if "id" in message:
            if method:
                self.retain_request('client', message['id'], len(payload), thread_id)
                self.client_requests[message["id"]] = (method, params)
                if method == 'thread/resume':
                    self.report_held_threads()
                if not thread_id and method in GLOBAL_TRANSITIONS:
                    self.global_transitions[('client', message['id'])] = time.monotonic() + 30
            else:
                self.release_request('server', message['id'])
                self.server_requests.pop(message["id"], None)
        self.send('server', payload)

    def forward_server(self, message, payload):
        method, params = message.get("method"), message.get("params") or {}
        thread_id = params.get("threadId")
        if not method and self.discard_cancelled('client', message.get('id')):
            return
        if (method == 'thread/closed' and thread_id in self.idle.sleeping
                and (self.idle.threads.get(thread_id) or {}).get('parent')):
            # 서버가 내린 잠든 하위 대화는 부모가 다시 실행할 때 서버가 이 연결을 다시 구독시킨다.
            if not (thread_id in self.wakeups or thread_id in self.wake_requests or thread_id in self.resuming
                    or self.deferred.get(thread_id)):
                self.idle.forget(thread_id)
            return
        if method in ('thread/archived', 'thread/deleted') and thread_id:
            self.cancel_thread_requests(thread_id, method)
            self.plugin_hooks.forget(thread_id)
        if method in ('thread/archived', 'thread/deleted') or (method == 'thread/closed' and thread_id not in self.idle.sleeping):
            self.external_roots.pop(thread_id, None)
            self.explicit_resumes.pop(thread_id, None)
            self.unsubscribe_waiters.pop(thread_id, None)
            for request_id, (operation, saved) in list(self.client_requests.items()):
                if operation == 'thread/resume' and saved.get('threadId') == thread_id:
                    self.client_requests.pop(request_id)
                    self.release_request('client', request_id)
            if (thread_id == self.idle.inspecting
                    or self.check_id and thread_id == self.check_params.get('threadId')):
                self.cancel_inspection()
            for owner in list(self.wakeups):
                if self.wake_target(owner) == thread_id:
                    self.wakeups.pop(owner)
                    self.flush_deferred(owner, failed=True)
            pending = self.wake_requests.pop(thread_id, None)
            if pending:
                self.pending.pop(pending[0], None)
            self.idle.forget(thread_id)
            self.clear_uncertain_unsubscribe(thread_id)
            self.wake_retry_limits.pop(thread_id, None)
            self.retried_timeouts.discard(thread_id)
            self.resuming.discard(thread_id)
            self.discoveries.pop(thread_id, None)
            self.wakeups.pop(thread_id, None)
            self.flush_deferred(thread_id, failed=True)
            self.report_held_threads()
        if (method == "thread/status/changed" and thread_id in self.idle.sleeping
                and params["status"]["type"] != "notLoaded"
                and (self.idle.threads[thread_id]["parent"] or params["status"]["type"] == "active")):
            # unload 유예 중 owner가 다시 시작한 자식은 자동 재구독되지 않는다.
            self.wakeups.setdefault(thread_id, 0)
            self.next_wake_check = 0
        if "id" in message:
            if method:
                self.retain_request('server', message['id'], len(payload), thread_id)
                self.server_requests[message["id"]] = thread_id
            else:
                self.release_request('client', message['id'])
                data = (message.get('error') or {}).get('data')
                if not self.drain_reported and isinstance(data, dict) and data.get('reason') == 'serverShuttingDown':
                    self.report_drain()
                request = self.client_requests.pop(message["id"], None)
                if request and request[0] in ('thread/realtime/start', 'thread/realtime/stop') and 'result' in message:
                    self.realtime_changed(request[1].get('threadId'), request[0].endswith('/start'))
                if request and "result" in message and request[0] in ("thread/start", "thread/resume", "thread/fork"):
                    self.clear_uncertain_unsubscribe(message['result']['thread']['id'])
                    self.idle.track(message["result"], request[1], time.monotonic())
                    if request[0] != "thread/start" and not message["result"]["thread"].get("parentThreadId"):
                        # 기존 runtime의 evicted ephemeral 자식 상태는 RPC로 열거할 수 없다.
                        self.idle.preserve(message["result"]["thread"]["id"])
                    thread = message["result"]["thread"]
                    if not thread.get("parentThreadId") and not thread.get("ephemeral"):
                        self.opened(thread["id"])
                if request and "result" in message and request[0] == "review/start":
                    review = message["result"].get("reviewThreadId")
                    if review and review not in self.idle.threads:
                        # 서버가 리뷰를 다른 대화에서 돌리면 그 대화도 이 터미널이 연 대화다. 응답에 그 대화의 설정이
                        # 없어 쉬게 한 뒤 다시 열 수 없으므로 ephemeral이 빠진 대화처럼 내려놓지 않는다.
                        self.idle.track({"thread": {"id": review}}, {}, time.monotonic())
                if request and request[0] == "thread/unsubscribe" and "result" in message:
                    owner = request[1].get('threadId')
                    if owner in self.unsubscribe_waiters and owner in self.idle.threads:
                        self.idle.sleeping.add(owner)
                    else:
                        self.idle.forget(owner)
                if request and request[0] == "thread/resume":
                    owner = request[1].get("threadId")
                    self.resuming.discard(owner)
                    self.explicit_resumes.pop(owner, None)
                    self.flush_deferred(owner, failed="result" not in message)
                    self.report_held_threads()
        if method in ('thread/environment/connected', 'thread/environment/disconnected') and thread_id:
            environment = params.get('environmentId')
            if method.endswith('/connected'):
                if thread_id not in self.idle.environments and len(self.idle.environments) >= self.request_limit:
                    raise OSError('Too many undiscovered environments')
                connected = self.idle.environments[thread_id]
                if environment not in connected and len(connected) >= self.request_limit:
                    raise OSError('Too many connected environments')
                connected.add(environment)
            elif thread_id in self.idle.environments:
                connected = self.idle.environments[thread_id]
                connected.discard(environment)
                if not connected:
                    self.idle.environments.pop(thread_id, None)
            self.idle.touch(thread_id, time.monotonic())
        if method in ('thread/realtime/started', 'thread/realtime/closed'):
            self.realtime_changed(thread_id, method.endswith('/started'))
        if thread_id and method and (method == "thread/status/changed" or method.startswith(("thread/goal/", "thread/queue/"))):
            self.idle.touch(thread_id, time.monotonic())
        if thread_id and method in ("turn/started", "turn/completed", "item/started", "item/completed"):
            # owner가 자식을 다시 실행하면 서버가 이 연결을 자동으로 재구독시킨다.
            self.idle.sleeping.discard(thread_id)
            self.idle.touch(thread_id, time.monotonic())
        # 이 알림은 실제 sticky 설정이 달라질 때만 온다. 오래된 설정으로 resume하지 않는다.
        if method == "thread/settings/updated":
            self.idle.preserve(thread_id)
            if thread_id in self.idle.sleeping:
                overrides = self.idle.threads[thread_id]['params']
                if params.get('permissionsChanged'):
                    for key in ('sandbox', 'permissions'):
                        overrides.pop(key, None)
                    if isinstance(overrides.get('config'), dict):
                        overrides['config'] = {key: value for key, value in overrides['config'].items()
                                               if key not in ('sandbox_mode', 'permissions', 'approval_policy')
                                               and not key.startswith('sandbox_')}
                for key, value in params.get('threadSettings', {}).items():
                    if value is None:
                        overrides.pop(key, None)
                    elif key in RESUME_FIELDS:
                        overrides[key] = value
        if method == "serverRequest/resolved":
            self.release_request('server', params['requestId'])
            self.server_requests.pop(params["requestId"], None)
        # 자식부터 회수한다. parent의 loaded 자식 검사가 끝날 때까지 parent는 유지된다.
        if method == "thread/started":
            parent = params["thread"].get("parentThreadId")
            if parent and not self.owns(parent):
                self.release_foreign(params["thread"]["id"])
                return
            if parent and params["thread"]["id"] not in self.idle.threads:
                self.idle.track(params, {}, time.monotonic())
        elif (method == "thread/status/changed" and thread_id not in self.idle.threads
                and self.external_roots.get(thread_id, 0) <= time.monotonic()):
            if thread_id not in self.discoveries:
                if len(self.discoveries) >= self.request_limit:
                    raise OSError('Too many undiscovered threads')
                self.discovery_revision += 1
                self.discoveries[thread_id] = None
        self.send('client', payload)
        if 'plugin_hook' in message and self.owns(thread_id):
            try:
                warning = self.plugin_hooks.notice(thread_id, params['turnId'], message['plugin_hook'])
            except OSError:
                return  # An unreadable declaration cannot confirm recovery.
            if warning:
                self.send('client', json.dumps({'method': 'warning',
                                                'params': {'threadId': thread_id, 'message': warning}}).encode())

    def held_threads(self):
        """이 터미널이 추적하거나 지금 다시 여는(thread/resume 응답 전) 대화다. 재접속 직후에는 부모의 resume 응답보다
        그 대화가 띄운 하위 에이전트의 알림이 먼저 올 수 있다."""
        return self.idle.threads.keys() | {params.get('threadId') for method, params in self.client_requests.values()
                                           if method == 'thread/resume' and params.get('threadId')}

    def owns(self, thread_id):
        return thread_id in self.held_threads()

    def report_held_threads(self):
        self.held_changed(self.held_threads())

    def release_foreign(self, thread_id):
        """The server subscribes every connection to each sub-agent it starts; this terminal keeps only its own."""
        if thread_id not in self.idle.threads:
            self.idle.environments.pop(thread_id, None)
            self.discoveries.pop(thread_id, None)
        self.serial += 1
        self.send('server', json.dumps({'id': self.prefix + str(self.serial), 'method': 'thread/unsubscribe',
                                        'params': {'threadId': thread_id}}).encode())

    def report_drain(self):
        # Codex는 drain을 클라이언트에 알리지 않는다. 새 턴을 거절한 이 응답이 감독이 drain을 알 유일한 신호다.
        try:
            pid, started = peer_process(self.upstream.socket)
            save({"pid": pid, "pid_start": started, "observed_at": time.time()}, DRAIN_REPORT)
        except (OSError, UsageUnavailable):
            # 보고하지 못해도 거절 응답은 터미널에 전달하고, 다음 거절에서 다시 보고한다.
            return
        self.drain_reported = True

    def clear_uncertain_unsubscribe(self, owner):
        matches = [key for key, value in self.uncertain_unsubscribes.items() if value == owner]
        for key in matches:
            self.uncertain_unsubscribes.pop(key)
        if matches:
            self.early_closes.pop(owner, None)
        return bool(matches)

    def realtime_changed(self, owner, active):
        if owner in self.idle.threads:
            if active:
                self.idle.realtime.add(owner)
            else:
                self.idle.realtime.discard(owner)
            self.idle.touch(owner, time.monotonic())

    def discard_cancelled(self, side, request_id):
        key = (side, request_id)
        if key in self.cancelled_requests:
            self.cancelled_requests.remove(key)
            return True
        return False

    def cancel_thread_requests(self, thread_id, notification):
        for (side, request_id), owner in list(self.request_owners.items()):
            if owner != thread_id:
                continue
            operation = self.client_requests.get(request_id, (None,))[0] if side == 'client' else None
            if (operation, notification) in (('thread/archive', 'thread/archived'), ('thread/delete', 'thread/deleted')):
                continue
            if len(self.cancelled_requests) >= self.request_limit:
                raise OSError('Reconnect to discard outstanding deleted-thread replies')
            self.cancelled_requests.add((side, request_id))
            (self.client_requests if side == 'client' else self.server_requests).pop(request_id, None)
            self.release_request(side, request_id)
            self.send(side, json.dumps({'id': request_id, 'error': {
                'code': -32600, 'message': 'Thread no longer available'}}).encode())

    def retain_request(self, side, request_id, size, owner=None):
        key = (side, request_id)
        if (key in self.cancelled_requests or key in self.request_sizes or len(self.request_sizes) >= self.request_limit
                or self.request_bytes + size > self.request_byte_limit):
            raise OSError('Too many pending proxy requests')
        self.request_sizes[key] = size
        self.request_owners[key] = owner
        self.owner_counts[owner] += 1
        self.request_bytes += size

    def release_request(self, side, request_id):
        key = (side, request_id)
        self.global_transitions.pop(key, None)
        if key in self.request_owners:
            owner = self.request_owners.pop(key)
            self.owner_counts[owner] -= 1
            if not self.owner_counts[owner]:
                del self.owner_counts[owner]
        self.request_bytes -= self.request_sizes.pop((side, request_id), 0)


def remove_stale_proxies(base):
    """Folders whose recorded proxy no longer runs, left when a terminal and its proxy were killed."""
    import shutil
    for folder in base.glob('codex-idle-*'):
        try:
            os.kill(json.loads((folder / 'tui.json').read_text())['pid'], 0)
        except ProcessLookupError:
            shutil.rmtree(folder, ignore_errors=True)
        except (OSError, ValueError, KeyError, TypeError, OverflowError, RecursionError):
            continue


def keep_status_file(path, stop):
    while not stop.wait(STATUS_TOUCH_SECONDS):
        try:
            os.utime(path)
        except OSError:
            pass


def start_proxy(upstream, delay):
    # 실행기 쪽에서만 쓰는 두 모듈이다. 중계기 프로세스가 불러오면 tempfile이 끌어오는 shutil, random, bz2, lzma와 함께
    # 중계기마다 RSS 1.2MiB를 더 차지한다(12-07 측정, 3.10).
    import subprocess
    import tempfile
    directory = Path(tempfile.mkdtemp(prefix="codex-idle-"))
    if len(os.fsencode(directory / 'tui.sock')) >= 104:
        directory.rmdir()
        directory = Path(tempfile.mkdtemp(prefix="codex-idle-", dir="/tmp"))
    endpoint = directory / "tui.sock"
    read_fd = write_fd = None
    process = None
    try:
        remove_stale_proxies(directory.parent)
        read_fd, write_fd = os.pipe()
        # macOS malloc otherwise keeps freed large blocks dirty for the proxy's whole life, 2 to 5 times
        # each large message it relayed (measured 2026-12-01).
        # 모듈로 띄워 실행기가 idle을 import하며 만든 바이트코드로 시작한다. 스크립트로 띄우면 idle.py를 매번 컴파일하고
        # 그 메모리(RSS 약 5MiB, 12-07 측정, 3.10)가 중계기가 사는 동안 남는다.
        process = subprocess.Popen(
            [sys.executable, '-m', 'idle', str(upstream), str(endpoint), str(delay), str(os.getpid()), str(write_fd)],
            pass_fds=(write_fd,), cwd=Path(__file__).resolve().parent,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True, env=dict(os.environ, MallocSpaceEfficient='1'),
        )
        os.close(write_fd)
        write_fd = None
        if wait_ready([read_fd], timeout=10) and os.read(read_fd, 1) == b'1' and process.poll() is None:
            return endpoint
        raise UsageUnavailable("Idle resource proxy did not start")
    except BaseException:
        try:
            if process is not None and process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=2)
        finally:
            if directory.exists():
                endpoint.unlink(missing_ok=True)
                endpoint.with_suffix('.json').unlink(missing_ok=True)
                directory.rmdir()
        raise
    finally:
        if read_fd is not None:
            os.close(read_fd)
        if write_fd is not None:
            os.close(write_fd)


def serve(upstream, endpoint, delay, owner_pid, ready_fd=None):
    endpoint = Path(endpoint)
    listener = stop = waiting = None
    stopping = False
    identity = None
    def finished():
        nonlocal stopping
        if not stopping:
            stopping = bool(stop.control([], 1, 0))
        return stopping
    # held_threads는 이 터미널이 붙잡은 대화다. 처음부터 빈 목록으로 두어 목록을 알리지 않는 옛 중계기와 구별되게 하고,
    # 서버에 다시 붙는 동안에도 직전 목록을 둔다(비우면 그사이 실행 중인 턴이 터미널 없는 턴으로 보인다).
    status = {'pid': os.getpid(), 'owner_pid': owner_pid, 'started_at': time.time(),
              'source_revision': SOURCE_REVISION, 'connected': False, 'connections': 0, 'held_threads': []}
    status_kept = threading.Event()
    def record_status():
        try:
            save(status, endpoint.with_suffix('.json'))
        except OSError as error:
            print(f'Proxy status unavailable: {type(error).__name__}', file=sys.stderr)
    def record_thread(thread_id):
        status['thread_id'] = thread_id
        record_status()
    def record_held_threads(threads):
        held = sorted(threads)
        if held != status['held_threads']:
            status['held_threads'] = held
            record_status()
    try:
        plugin_hooks = PluginHooks(Path(upstream).parent)
        listener = socket.socket(socket.AF_UNIX)
        stop = select.kqueue()
        waiting = selectors.DefaultSelector()
        # Kernel registration follows this process incarnation, even after reparenting/PID reuse.
        # 신호는 main()이 무시로 둬도 kqueue에 기록된다(kqueue(2) EVFILT_SIGNAL).
        stop.control([select.kevent(owner_pid, filter=select.KQ_FILTER_PROC,
                                    flags=select.KQ_EV_ADD | select.KQ_EV_ONESHOT, fflags=select.KQ_NOTE_EXIT),
                      *(select.kevent(number, filter=select.KQ_FILTER_SIGNAL, flags=select.KQ_EV_ADD)
                        for number in (signal.SIGTERM, signal.SIGHUP))], 0, 0)
        listener.bind(str(endpoint))
        info = endpoint.stat()
        identity = (info.st_dev, info.st_ino)
        os.chmod(endpoint, 0o600)
        listener.listen(1)
        waiting.register(listener, selectors.EVENT_READ)
        waiting.register(stop, selectors.EVENT_READ)
        record_status()
        threading.Thread(target=keep_status_file, args=(endpoint.with_suffix('.json'), status_kept),
                         daemon=True).start()
        if ready_fd is not None:
            os.write(ready_fd, b'1')
            os.close(ready_fd)
            ready_fd = None
        # 연결이 기다린다고 알린 뒤에만 accept하므로 이 시간은 그사이 연결이 사라진 드문 경우의 상한이다.
        listener.settimeout(1)
        while not finished():
            if not any(key.fileobj is listener for key, _ in waiting.select()):
                continue
            try:
                connection, _ = listener.accept()
            except socket.timeout:
                continue
            except OSError as error:
                if error.errno not in (errno.ECONNABORTED, errno.ECONNRESET, errno.EINTR, errno.EAGAIN,
                                       errno.EMFILE, errno.ENFILE, errno.ENOBUFS, errno.ENOMEM):
                    raise
                time.sleep(.2)
                continue
            server = None
            try:
                client = ClientSocket(connection, stop)
                server = UnixWebSocket(upstream, owner_watch=stop)
                status.update(connected=True, connections=status['connections'] + 1,
                              connected_at=time.time())
                record_status()
                # TUI가 새 initialize/resume로 복구한다. 이전 요청은 재전송하지 않는다.
                Proxy(client, server, delay, Path(upstream).with_name(SWITCH_GATE), record_thread,
                      plugin_hooks, record_held_threads).run(stop)
            except (OSError, EOFError):
                # 서버가 아직 없거나 연결이 끊겨도 같은 주소로 다음 재접속을 받는다.
                pass
            finally:
                connection.close()
                if server:
                    server.close()
                status['connected'] = False
                record_status()
    finally:
        status_kept.set()
        if ready_fd is not None:
            os.close(ready_fd)
        for resource in (waiting, stop, listener):
            if resource is not None:
                resource.close()
        if identity is not None:
            try:
                current = endpoint.stat()
            except FileNotFoundError:
                current = None
            if current is None or (current.st_dev, current.st_ino) == identity:
                endpoint.unlink(missing_ok=True)
                status_file = endpoint.with_suffix('.json')
                try:
                    if json.loads(status_file.read_text()).get('pid') == status['pid']:
                        status_file.unlink(missing_ok=True)
                except (OSError, ValueError, AttributeError):
                    pass
                try:
                    endpoint.parent.rmdir()
                except OSError:
                    pass  # Another owner or an unrecognized status file remains.


def main(arguments):
    # 중계기는 터미널이 열린 동안 며칠씩 살고, 그사이 Homebrew가 이 Python을 올리면 옛 표준 라이브러리를 지운다.
    # drain 보고가 쓰는 ctypes(base.process_start)를 지금 불러 두지 않으면 그 뒤 첫 보고의 import가 실패해 중계기가
    # 끝나고 터미널 소켓이 지워진다. 중계기마다 0.3~0.6MiB와 3~4ms가 든다(12-01 측정, 3.10·3.14).
    import ctypes  # noqa: F401
    # 로그아웃과 재시작은 SIGTERM이나 SIGHUP을 보낸다. 두 신호는 무시로 두고 serve()의 kqueue가 받아 소켓 폴더를 지우며
    # 끝난다. Python 처리기는 두지 않는다: 처리기가 예외를 내면 CPython이 처리기를 부르는 바이트코드 사이, 곧 queue의
    # Condition.__enter__가 잠금을 잡은 직후를 끊어 그 잠금이 잡힌 채 남고 중계기가 멈췄다.
    for number in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(number, signal.SIG_IGN)
    serve(arguments[0], arguments[1], float(arguments[2]), int(arguments[3]),
          int(arguments[4]) if len(arguments) > 4 else None)


if __name__ == "__main__":
    main(sys.argv[1:])
