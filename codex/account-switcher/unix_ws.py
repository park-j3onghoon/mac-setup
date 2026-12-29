"""Small RFC 6455 client for Codex's local Unix socket; no external listener."""

import base64
import hashlib
from contextlib import nullcontext
from functools import lru_cache
import os
import select
import selectors
import socket
import struct
import threading
import time


WRITE_TIMEOUT = 30
# macOS AF_UNIX stream은 보내는 쪽 송신 버퍼만큼만 한 번에 넘긴다(net.local.stream.sendspace 기본 8 KiB).
SEND_BUFFER_BYTES = 1 << 20
# 블로킹 소켓의 send가 버퍼가 비기를 기다리는 상한(struct timeval, 50ms). macOS의 AF_UNIX send는 빈 공간보다
# 큰 쓰기에서 MSG_DONTWAIT을 무시하고 블록한다(2026-12-01 실측). 이 상한으로 쓰기 제한시간과 취소를 지킨다.
SEND_WAIT = struct.pack('qi4x', 0, 50_000)
# A frame this small is copied once into a single send; a larger payload is not copied.
SINGLE_WRITE = 16 << 10
# 연결된 AF_UNIX 소켓은 보내는 쪽 송신 버퍼와 받는 쪽 수신 버퍼(기본 8 KiB) 모두에 이만큼 자리가 있을 때만 poll이
# 쓰기 가능을 알린다(xnu sowriteable). 그때 이 크기까지의 프레임은 send 한 번에 다 들어가 기다리지 않는다.
SEND_LOW_WATER = 2048
# 가장 긴 WebSocket 프레임 머리(10바이트)와 마스크(4바이트).
FRAME_OVERHEAD = 14


@lru_cache(maxsize=256)
def xor_table(key):
    return bytes(value ^ key for value in range(256))


def wait_ready(objects, *, writing=False, timeout=None):
    event = selectors.EVENT_WRITE if writing else selectors.EVENT_READ
    with selectors.DefaultSelector() as selector:
        for item in objects:
            selector.register(item, event)
        return [key.fileobj for key, _ in selector.select(timeout)]


def prepare_stream(connection):
    connection.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, SEND_BUFFER_BYTES)
    connection.setsockopt(socket.SOL_SOCKET, socket.SO_SNDTIMEO, SEND_WAIT)
    connection.setsockopt(socket.SOL_SOCKET, socket.SO_SNDLOWAT, SEND_LOW_WATER)


def write_all(connection, parts, deadline, cancel=None, guard=None):
    """먼저 보내고 버퍼가 차 있을 때만 기다린다.

    소켓은 블로킹 그대로 둬 수신 스레드가 recv 한 번으로 기다리게 한다. send는 prepare_stream의 SO_SNDTIMEO만큼만
    블록한다. stdio 파이프 descriptor는 non-blocking이다.
    """
    written = 0
    try:
        for data in parts:
            remaining = memoryview(data)
            while remaining:
                timeout = deadline - time.monotonic()
                if timeout <= 0 or cancel is not None and cancel.is_set():
                    raise TimeoutError('Codex transport write timed out')
                try:
                    with guard() if guard is not None else nullcontext():
                        count = os.write(connection, remaining) if isinstance(connection, int) else connection.send(remaining)
                except BlockingIOError:
                    timeout = deadline - time.monotonic()
                    if timeout <= 0:
                        raise TimeoutError('Codex transport write timed out') from None
                    wait_ready([connection], writing=True, timeout=min(.05, timeout) if cancel is not None else timeout)
                    continue
                if not count:
                    raise OSError('Codex transport closed while writing')
                written += count
                remaining = remaining[count:]
    except (OSError, ValueError) as error:
        error.bytes_written = written
        raise


def mask_payload(data, mask):
    result = bytearray(data)
    for index, key in enumerate(mask):
        result[index::4] = data[index::4].translate(xor_table(key))
    return result


def read_handshake(connection, deadline=None, owner_watch=None):
    """An owner exit must interrupt even a partially completed upgrade."""
    end = time.monotonic() + 10
    if deadline is not None:
        end = min(end, deadline)
    buffer = b""
    while b"\r\n\r\n" not in buffer:
        remaining = end - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("WebSocket handshake timed out")
        if owner_watch is not None:
            ready = wait_ready([connection, owner_watch], timeout=remaining)
            if owner_watch in ready:
                raise EOFError("Terminal exited during WebSocket handshake")
            if not ready:
                raise TimeoutError("WebSocket handshake timed out")
            remaining = end - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("WebSocket handshake timed out")
        connection.settimeout(remaining)
        block = connection.recv(4096)
        if not block:
            raise OSError("Invalid WebSocket handshake")
        buffer += block
        if len(buffer) > 16384 + 3 and b"\r\n\r\n" not in buffer:
            raise OSError("Invalid WebSocket handshake")
    header, rest = buffer.split(b"\r\n\r\n", 1)
    if len(header) > 16384:
        raise OSError("Invalid WebSocket handshake")
    return header, rest


class UnixWebSocket:
    message_limit = 16 * 1024 * 1024
    fragment_limit = 4096
    deadline = None

    def __init__(self, path, *, deadline=None, owner_watch=None):
        self.deadline = deadline
        self.socket = socket.socket(socket.AF_UNIX)
        self.lock = threading.Lock()
        self.buffer = b""
        try:
            prepare_stream(self.socket)
            self.socket.settimeout(10)
            self._apply_deadline()
            self.socket.connect(str(path))
            key = base64.b64encode(os.urandom(16)).decode()
            request = ("GET / HTTP/1.1\r\nHost: localhost\r\nUpgrade: websocket\r\n"
                       "Connection: Upgrade\r\nSec-WebSocket-Version: 13\r\n"
                       f"Sec-WebSocket-Key: {key}\r\n\r\n")
            self._apply_deadline()
            self.socket.sendall(request.encode())
            header, self.buffer = read_handshake(self.socket, deadline, owner_watch)
            lines = header.decode("ascii").split("\r\n")
            headers = {name.strip().lower(): value.strip()
                       for name, value in (line.split(":", 1) for line in lines[1:] if ":" in line)}
            expected = base64.b64encode(hashlib.sha1(
                (key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()
            ).digest()).decode()
            if " 101 " not in lines[0] or headers.get("sec-websocket-accept", "") != expected:
                raise OSError("Codex socket refused the WebSocket handshake")
            self.socket.settimeout(None)
        except BaseException:
            self.socket.close()
            raise

    def _apply_deadline(self):
        if self.deadline is not None:
            remaining = self.deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Codex socket deadline expired")
            self.socket.settimeout(remaining)

    def frame(self, opcode, data):
        length = len(data)
        if length < 126:
            header = bytes([0x80 | opcode, 0x80 | length])
        elif length < 65536:
            header = bytes([0x80 | opcode, 0xFE]) + struct.pack("!H", length)
        else:
            header = bytes([0x80 | opcode, 0xFF]) + struct.pack("!Q", length)
        mask = os.urandom(4)
        masked = mask_payload(data, mask)
        return (header + mask + masked,) if length <= SINGLE_WRITE else (header + mask, masked)

    def send_frame(self, opcode, data, deadline=None, **options):
        cancel = options.get('cancel')
        if ((cancel is not None and cancel.is_set())
                or (deadline is not None and time.monotonic() >= deadline)
                or (self.deadline is not None and time.monotonic() >= self.deadline)):
            error = TimeoutError('Codex transport write deadline expired')
            error.bytes_written = 0
            raise error
        self.write(self.frame(opcode, data), deadline, **options)

    def send_now(self, data):
        """작은 메시지를 버퍼에 자리가 있을 때만 기다리지 않고 쓴다. 쓰지 못하면 아무것도 보내지 않고 BlockingIOError를 낸다.
        macOS AF_UNIX의 send는 MSG_DONTWAIT을 무시하고 자리가 날 때까지 블록하므로 poll로 자리를 먼저 본다."""
        if self.deadline is not None and self.deadline <= time.monotonic():
            raise TimeoutError("Codex socket deadline expired")
        if len(data) + FRAME_OVERHEAD > SEND_LOW_WATER or not self.lock.acquire(blocking=False):
            raise BlockingIOError
        try:
            room = select.poll()
            room.register(self.socket, select.POLLOUT)
            if not room.poll(0):
                raise BlockingIOError
            deadline = time.monotonic() + WRITE_TIMEOUT
            write_all(self.socket, self.frame(1, data), min(deadline, self.deadline) if self.deadline is not None else deadline)
        finally:
            self.lock.release()

    def write(self, parts, deadline=None, *, cancel=None, guard=None):
        deadline = time.monotonic() + WRITE_TIMEOUT if deadline is None else deadline
        if self.deadline is not None:
            deadline = min(deadline, self.deadline)
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or cancel is not None and cancel.is_set():
                error = TimeoutError('Codex transport write lock timed out')
                error.bytes_written = 0
                raise error
            if self.lock.acquire(timeout=min(.05, remaining) if cancel is not None else remaining):
                break
        try:
            write_all(self.socket, parts, deadline, cancel, guard)
        finally:
            self.lock.release()

    def send(self, data, deadline=None, **options):
        self.send_frame(1, data, deadline, **options)

    def _read(self, count):
        if self.deadline is not None and time.monotonic() >= self.deadline:
            raise TimeoutError("Codex socket deadline expired")
        offset = getattr(self, 'buffer_offset', 0)
        buffered = self.buffer[offset:offset + count]
        self.buffer_offset = offset + len(buffered)
        if self.buffer_offset >= len(self.buffer):
            self.buffer, self.buffer_offset = b'', 0
        if len(buffered) == count:
            return buffered
        # A short read may be as small as one byte. Keep one buffer, not a list entry per read.
        body = bytearray(buffered)
        while len(body) < count:
            remaining = count - len(body)
            self._apply_deadline()
            data = self.socket.recv(max(4096, min(65536, remaining)))
            if not data:
                raise EOFError("Codex socket closed")
            self.buffer = data[remaining:]
            if not body and len(data) >= count:
                return data[:count]
            body.extend(data[:remaining])
        return bytes(body)

    def messages(self):
        chunks = []
        message_size = 0
        while True:
            first, second = self._read(2)
            opcode, final = first & 15, bool(first & 128)
            if first & 112:
                raise OSError("Unexpected WebSocket extension")
            length = second & 127
            if opcode in (8, 9, 10):
                if not final or length > 125:
                    raise OSError("Invalid WebSocket control frame")
            elif opcode != (0 if chunks else 1):
                raise OSError("Invalid Codex socket frame sequence")
            if length == 126:
                length = struct.unpack("!H", self._read(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._read(8))[0]
            if (length > self.message_limit
                    or (opcode in (0, 1) and message_size + length > self.message_limit)):
                raise OSError("Oversized Codex socket message")
            if opcode in (0, 1) and len(chunks) >= self.fragment_limit:
                raise OSError('Too many Codex socket fragments')
            mask = self._read(4) if second & 128 else None
            data = self._read(length)
            if mask:
                data = mask_payload(data, mask)
            if opcode == 8:
                return
            if opcode == 9:
                self.send_frame(10, data)
                continue
            if opcode == 10:
                continue
            chunks.append(data)
            message_size += len(data)
            del data
            if final:
                payload = b"".join(chunks)
                chunks, message_size = [], 0
                yield payload
                del payload

    def close(self):
        try:
            self.socket.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self.socket.close()
