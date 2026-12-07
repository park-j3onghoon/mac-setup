import socket
import struct
import threading
import time
import unittest
from unittest.mock import patch

from idle import ClientSocket
from unix_ws import FRAME_OVERHEAD, SEND_LOW_WATER, UnixWebSocket, prepare_stream, write_all


class Socket:
    def __init__(self, incoming=b""):
        self.incoming = incoming
        self.sent = b""
        self.sends = 0

    def recv(self, count):
        result, self.incoming = self.incoming[:count], self.incoming[count:]
        return result

    def send(self, data):
        self.sends += 1
        self.sent += data
        return len(data)


def connection(incoming=b"", kind=UnixWebSocket):
    client = object.__new__(kind)
    client.socket = Socket(incoming)
    client.buffer = b""
    client.lock = threading.Lock()
    return client


class WebSocketTest(unittest.TestCase):
    def test_frames_are_sent_without_waiting_and_the_socket_stays_blocking(self):
        """버퍼에 자리가 있으면 기다리지 않고 바로 보내고 수신 스레드가 recv 한 번으로 기다리도록 소켓을 블로킹으로 둔다."""
        left, right = socket.socketpair()
        self.addCleanup(left.close)
        self.addCleanup(right.close)
        prepare_stream(left)
        sender, receiver = connection(), connection()
        sender.socket, receiver.socket = left, right

        with patch('unix_ws.wait_ready', side_effect=AssertionError('waited before a writable send')):
            for _ in range(3):
                sender.send(b'{}')
        received = receiver.messages()

        self.assertEqual([next(received) for _ in range(3)], [b'{}'] * 3)
        self.assertTrue(left.getblocking())

    def test_large_messages_cross_in_megabyte_chunks(self):
        """송신 버퍼를 1 MiB로 키워 큰 응답을 macOS 기본 8 KiB 조각으로 쪼개 받는 쪽을 수백 번 깨우지 않는다."""
        left, right = socket.socketpair()
        self.addCleanup(left.close)
        self.addCleanup(right.close)
        prepare_stream(left)
        size, reads = 4 << 20, 0
        writer = threading.Thread(target=write_all, args=(left, (b'x' * size,), time.monotonic() + 10))
        writer.start()

        received = 0
        while received < size:
            received += len(right.recv(size))
            reads += 1
        writer.join(10)

        self.assertLess(reads, 64)

    def test_small_message_is_written_at_once_while_the_peer_has_room(self):
        """받는 쪽 버퍼에 자리가 있으면 send_now는 작은 메시지를 기다리지 않고 바로 쓴다(12-01 점검 P-089)."""
        left, right = socket.socketpair()
        self.addCleanup(left.close)
        self.addCleanup(right.close)
        prepare_stream(left)
        sender, receiver = connection(kind=ClientSocket), connection()
        sender.socket, receiver.socket = left, right

        with patch('unix_ws.wait_ready', side_effect=AssertionError('waited for room')):
            sender.send_now(b'{"method":"item/agentMessage/delta"}')

        self.assertEqual(next(receiver.messages()), b'{"method":"item/agentMessage/delta"}')

    def test_message_is_left_to_the_writer_when_the_peer_buffer_is_short_of_room(self):
        """받는 쪽이 읽지 않아 자리가 SEND_LOW_WATER보다 적으면 send_now는 쓸 수 있는 만큼도 쓰지 않고, SO_SNDTIMEO만큼
        기다리지도 않은 채 BlockingIOError를 낸다. 그 메시지는 중계기의 송신 스레드가 맡는다."""
        left, right = socket.socketpair()
        self.addCleanup(left.close)
        self.addCleanup(right.close)
        prepare_stream(left)
        left.setblocking(False)
        queued = 0
        with self.assertRaises(BlockingIOError):
            while True:
                queued += left.send(b'x' * 4096)
        left.setblocking(True)
        received = len(right.recv(1000))
        sender = connection()
        sender.socket = left

        started = time.monotonic()
        with self.assertRaises(BlockingIOError):
            sender.send_now(b'{}')
        elapsed = time.monotonic() - started

        right.setblocking(False)
        with self.assertRaises(BlockingIOError):
            while True:
                received += len(right.recv(1 << 20))
        self.assertEqual(received, queued)
        self.assertLess(elapsed, .05)

    def test_message_past_the_low_water_mark_is_left_to_the_writer(self):
        """머리를 더해 SEND_LOW_WATER를 넘는 메시지는 버퍼가 비어 있어도 send_now가 쓰지 않는다. 한 번에 다 들어간다는
        보장이 없어서다."""
        left, right = socket.socketpair()
        self.addCleanup(left.close)
        self.addCleanup(right.close)
        prepare_stream(left)
        sender = connection()
        sender.socket = left

        with self.assertRaises(BlockingIOError):
            sender.send_now(b'x' * (SEND_LOW_WATER - FRAME_OVERHEAD + 1))

        right.setblocking(False)
        with self.assertRaises(BlockingIOError):
            right.recv(1)

    def test_empty_fragment_flood_is_rejected(self):
        """내용이 없는 fragment도 개수 상한을 넘으면 중단해 byte 상한 우회를 막는다."""
        client = connection(b'\x01\x00' + b'\x00\x00' * 4096 + b'\x80\x00')

        with self.assertRaises(OSError):
            next(client.messages())

    def setUp(self):
        ready = patch('unix_ws.wait_ready', side_effect=lambda objects, **opts: objects)
        ready.start()
        self.addCleanup(ready.stop)

    def test_fragmented_messages_and_ping_are_handled(self):
        client = connection(b'\x01\x02{"' + b'\x89\x01p' + b'\x00\x04a":1' + b'\x80\x01}')
        self.assertEqual(next(client.messages()), b'{"a":1}')
        self.assertEqual(client.socket.sent[0], 0x8A)

    def test_version_probe_read_expires_after_replying_to_ping(self):
        """ping에 응답한 뒤에도 첫 연결에서 정한 조회 종료 시각을 지킨다."""
        client = connection(b'\x89\x00')
        client.deadline = 2
        client.socket.settimeout = lambda remaining: None
        with patch('unix_ws.time.monotonic', side_effect=lambda: 3 if client.socket.sent else 1):
            with self.assertRaises(TimeoutError):
                next(client.messages())

    def test_short_medium_and_long_client_frames_are_masked(self):
        for size in (5, 300, 70000):
            with self.subTest(size=size):
                client = connection()
                data = b"x" * size
                client.send(data)
                frame = client.socket.sent
                self.assertEqual(frame[0], 0x81)
                self.assertTrue(frame[1] & 128)
                offset = 2 if size < 126 else 4 if size < 65536 else 10
                mask, encoded = frame[offset:offset + 4], frame[offset + 4:]
                self.assertEqual(bytes(value ^ mask[i % 4] for i, value in enumerate(encoded)), data)

    def test_small_frame_is_written_with_one_send(self):
        """작은 프레임은 머리와 본문을 합쳐 send 한 번으로 쓴다(프록시→TUI, 프록시·감독→서버)."""
        for kind in (UnixWebSocket, ClientSocket):
            with self.subTest(kind=kind.__name__):
                client = connection(kind=kind)

                client.send(b'{"method":"item/agentMessage/delta","params":{"delta":"' + b'x' * 250 + b'"}}')

                self.assertEqual(client.socket.sends, 1)

    def test_extended_server_frame_is_read(self):
        data = b"x" * 300
        client = connection(b'\x81\x7e' + struct.pack("!H", len(data)) + data)
        self.assertEqual(next(client.messages()), data)

    def test_masked_fragment_bytes_survive_unaligned_lengths(self):
        """여러 바이트 값·4바이트 경계 밖 길이의 masked frame을 원문 그대로 받는다."""
        for size in (0, 1, 3, 4, 5, 125, 300, 65537):
            with self.subTest(size=size):
                data = (bytes(range(256)) * (size // 256 + 1))[:size]
                sender = connection()
                sender.send(data)
                receiver = connection(sender.socket.sent)

                received = next(receiver.messages())

                self.assertEqual(received, data)

    def test_oversize_is_rejected_before_reading_payload(self):
        client = connection(b'\x81\x7f' + struct.pack("!Q", 20 * 1024 * 1024))
        with self.assertRaises(OSError):
            next(client.messages())

    def test_invalid_continuation_is_rejected(self):
        with self.assertRaises(OSError):
            next(connection(b'\x80\x01x').messages())

    def test_fragment_limit_is_checked_before_reading_continuation_payload(self):
        """앞 조각과 합쳐 한도를 넘는 continuation은 본문을 받기 전에 거절한다."""
        client = connection(b'\x01\x03abc' + b'\x80\x03')
        client.message_limit = 5

        with self.assertRaisesRegex(OSError, "Oversized"):
            next(client.messages())

    def test_coalesced_frames_and_partial_reads_preserve_messages(self):
        """한 번에 들어온 프레임과 여러 번 나뉜 읽기 모두 메시지 경계를 유지한다."""
        client = connection(b'\x81\x03one' + b'\x81\x03two')
        original_recv = client.socket.recv
        client.socket.recv = lambda count: original_recv(min(count, 1))

        messages = client.messages()
        first, second = next(messages), next(messages)

        self.assertEqual((first, second), (b'one', b'two'))

    def test_handshake_buffer_and_following_socket_bytes_preserve_frames(self):
        """handshake와 함께 온 프레임·다음 프레임 일부를 소켓의 남은 바이트와 연결한다."""
        client = connection(b'wo')
        client.buffer = b'\x81\x03one\x81\x03t'

        messages = client.messages()
        first, second = next(messages), next(messages)

        self.assertEqual((first, second), (b'one', b'two'))


if __name__ == "__main__":
    unittest.main()
