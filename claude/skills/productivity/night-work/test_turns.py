import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

HERE = Path(__file__).resolve().parent
SPEC = importlib.util.spec_from_file_location('turns', HERE / 'turns.py')
turns = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(turns)


def session(name, pid):
    return {'session': f'{name}-id', 'name': name, 'pid': pid, 'started': f'start-{pid}', 'what': 'work',
            'folder': None}


class TurnsTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.alive = {101, 102, 103}
        patches = [mock.patch.object(turns, 'process_start',
                                     side_effect=lambda pid: f'start-{pid}' if pid in self.alive else ''),
                   mock.patch.object(turns, 'POLL_SECONDS', 0.01)]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)

    def take_later(self, kind, me):
        thread = threading.Thread(target=turns.take, args=(self.root, kind, me))
        thread.start()
        self.addCleanup(thread.join, 5)
        return thread

    def test_turns_go_in_arrival_order_and_only_after_the_holder_gives(self):
        first, second, third = session('a', 101), session('b', 102), session('c', 103)
        turns.take(self.root, 'commit', first)
        waiting_second = self.take_later('commit', second)
        time.sleep(0.1)
        waiting_third = self.take_later('commit', third)
        time.sleep(0.1)

        self.assertEqual(turns.read(self.root, 'commit')['holder']['name'], 'a')
        turns.give(self.root, 'commit', first)
        waiting_second.join(5)

        self.assertEqual(turns.read(self.root, 'commit')['holder']['name'], 'b')
        self.assertTrue(waiting_third.is_alive())
        turns.give(self.root, 'commit', second)
        waiting_third.join(5)
        self.assertEqual(turns.read(self.root, 'commit')['holder']['name'], 'c')

    def test_only_the_holder_can_give(self):
        turns.take(self.root, 'phone', session('a', 101))

        with self.assertRaisesRegex(SystemExit, 'held by'):
            turns.give(self.root, 'phone', session('b', 102))

    def test_a_holder_that_ended_leaves_the_turn_needing_recovery_until_release(self):
        for kind in turns.KINDS:
            turns.take(self.root, kind, session('a', 101))
        self.alive.discard(101)

        shown = turns.describe(self.root)
        self.assertIn('commit [복구 필요]: a', shown)
        self.assertIn('phone [복구 필요]: a', shown)
        self.assertIn('commit [복구 필요]: a', turns.describe(self.root))
        with self.assertRaisesRegex(SystemExit, 'needs recovery'):
            turns.take(self.root, 'commit', session('b', 102))

        turns.release(self.root, 'commit')
        turns.take(self.root, 'commit', session('b', 102))
        self.assertEqual(turns.read(self.root, 'commit')['holder']['name'], 'b')
        self.assertEqual(turns.read(self.root, 'phone')['recovery'], 'needed')

    def test_a_take_that_ends_without_the_turn_leaves_the_queue(self):
        turns.take(self.root, 'commit', session('a', 101))
        refused = self.take_later('commit', session('b', 102))
        time.sleep(0.1)
        self.alive.discard(101)
        turns.describe(self.root)
        refused.join(5)
        turns.release(self.root, 'commit')

        self.take_later('commit', session('c', 103)).join(2)

        self.assertEqual(turns.read(self.root, 'commit')['holder']['name'], 'c')

    def test_the_same_session_resumed_under_a_new_pid_still_goes_through_recovery(self):
        turns.take(self.root, 'commit', session('a', 101))
        self.alive.discard(101)
        resumed = dict(session('a', 102), session='a-id')

        with self.assertRaisesRegex(SystemExit, 'needs recovery'):
            turns.take(self.root, 'commit', resumed)

    def test_giving_a_turn_clears_its_recovery_so_no_turn_needs_recovery_without_a_holder(self):
        turns.take(self.root, 'commit', session('a', 101))
        self.alive.discard(101)
        turns.describe(self.root)

        turns.give(self.root, 'commit', dict(session('a', 102), session='a-id'))

        data = turns.read(self.root, 'commit')
        self.assertEqual((data['holder'], data['recovery']), (None, None))

    def test_a_waiting_session_that_ended_leaves_the_queue(self):
        turns.take(self.root, 'commit', session('a', 101))
        waiting = self.take_later('commit', session('b', 102))
        time.sleep(0.1)
        self.alive.discard(102)

        self.assertEqual(turns.read(self.root, 'commit')['queue'], [])
        waiting.join(5)
        self.assertFalse(waiting.is_alive())
        turns.give(self.root, 'commit', session('a', 101))
        self.assertIsNone(turns.read(self.root, 'commit')['holder'])

    def test_the_phone_turn_keeps_the_folder(self):
        turns.take(self.root, 'phone', dict(session('a', 101), folder='/tmp/phone-run'))

        self.assertIn('folder=/tmp/phone-run', turns.describe(self.root))

    def test_a_closed_commit_turn_refuses_new_takers_but_not_the_phone(self):
        turns.close_commit(self.root, True)

        with self.assertRaisesRegex(SystemExit, 'closed'):
            turns.take(self.root, 'commit', session('a', 101))
        turns.take(self.root, 'phone', session('a', 101))
        turns.close_commit(self.root, False)
        turns.take(self.root, 'commit', session('a', 101))


class HeavyTest(unittest.TestCase):
    def test_the_next_waiting_command_runs_when_a_slot_holder_ends(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            command = [sys.executable, str(HERE / 'turns.py'), '--root', str(root), 'heavy']
            holders = [subprocess.Popen(command + ['sleep', '30'], stderr=subprocess.PIPE) for _ in range(2)]
            for holder in holders:
                self.assertEqual(holder.stderr.readline().strip(), b'heavy slot taken')
            waiting = subprocess.Popen(command + ['touch', str(root / 'ran')], stderr=subprocess.DEVNULL)
            time.sleep(4)
            self.assertFalse((root / 'ran').exists())

            holders[0].kill()
            waiting.wait(10)

            self.assertTrue((root / 'ran').exists())
            holders[1].kill()
            for holder in holders:
                holder.wait()
                holder.stderr.close()


    def test_a_ticket_left_by_a_killed_command_does_not_hold_the_line_when_its_pid_is_reused(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            line = turns.heavy_folder(root) / 'line'
            (line / f'1-{turns.os.getpid()}').write_text('Mon Jan  1 00:00:00 2026')

            subprocess.run([sys.executable, str(HERE / 'turns.py'), '--root', str(root), 'heavy',
                            'touch', str(root / 'ran')], stderr=subprocess.DEVNULL, timeout=10)

            self.assertTrue((root / 'ran').exists())


class ProcessStartTest(unittest.TestCase):
    def test_the_start_time_reads_the_same_in_a_korean_terminal_and_under_launchd(self):
        pid = turns.os.getpid()
        with mock.patch.dict(turns.os.environ, {'LANG': 'ko_KR.UTF-8', 'LC_ALL': 'ko_KR.UTF-8'}):
            korean = turns.process_start(pid)
        with mock.patch.dict(turns.os.environ, {'LANG': '', 'LC_ALL': ''}):
            plain = turns.process_start(pid)

        self.assertEqual(korean, plain)


class CurrentSessionTest(unittest.TestCase):
    def test_the_holder_is_the_session_whose_pid_is_an_ancestor(self):
        listing = [{'pid': 999, 'sessionId': 'other', 'id': 'other', 'name': 'other'},
                   {'pid': 500, 'sessionId': 'mine-id', 'id': 'mine', 'name': 'night-w1'}]
        parents = {turns.os.getpid(): 700, 700: 500, 500: 1}
        with mock.patch.object(turns, 'agents', return_value=listing), \
                mock.patch.object(turns, 'parent_of', side_effect=parents.get), \
                mock.patch.object(turns, 'process_start', return_value='start'):
            found = turns.current_session()

        self.assertEqual(json.dumps(found, sort_keys=True), json.dumps(
            {'name': 'night-w1', 'pid': 500, 'session': 'mine-id', 'started': 'start'}, sort_keys=True))


if __name__ == '__main__':
    unittest.main()
