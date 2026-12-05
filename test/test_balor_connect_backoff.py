"""Galvo connect loop: reset budget, backoff, one connect loop at a time."""

import os
import tempfile
import threading
import unittest
from unittest import mock

from meerk40t.balormk import controller as controller_mod
from meerk40t.balormk import usbtrace
from meerk40t.balormk.usb_connection import USBConnection
from test.test_balor_usb_retry import CMD, FailingConnection, ScriptedDevice, nodev


def usb_connection(device, calls):
    conn = USBConnection(lambda *a, **k: None)
    conn.channel._ = lambda s: s
    conn.devices[0] = device
    conn.interface[0] = None
    conn.disconnect_dispose = lambda d: calls.append("dispose")
    real_reset = conn.disconnect_reset

    def reset(d):
        calls.append("reset")
        real_reset(d)

    conn.disconnect_reset = reset
    return conn


class TestResetBudget(unittest.TestCase):
    def test_failures_reset_once_per_budget(self):
        calls = []
        dev = ScriptedDevice(writes=[nodev(), nodev(), nodev()])
        conn = usb_connection(dev, calls)
        conn.allow_reset(1)
        for _ in range(3):
            conn.devices[0] = dev
            with self.assertRaises(ConnectionError):
                conn.write(0, CMD)
        self.assertEqual(dev.resets, 1)
        conn.allow_reset(1)
        conn.devices[0] = dev
        dev.writes = [nodev()]
        with self.assertRaises(ConnectionError):
            conn.write(0, CMD)
        self.assertEqual(dev.resets, 2)

    def test_reset_before_dispose(self):
        calls = []
        dev = ScriptedDevice(writes=[nodev()])
        conn = usb_connection(dev, calls)
        with self.assertRaises(ConnectionError):
            conn.write(0, CMD)
        self.assertEqual(calls, ["reset", "dispose"])

    def test_clean_close_does_not_reset(self):
        calls = []
        dev = ScriptedDevice()
        conn = usb_connection(dev, calls)
        conn.close(0)
        self.assertEqual(dev.resets, 0)
        self.assertEqual(calls, ["dispose"])
        self.assertFalse(conn.is_open(0))


class BudgetedFailingConnection(FailingConnection):
    def __init__(self):
        super().__init__()
        self.allowed = []

    def allow_reset(self, count=1):
        self.allowed.append(count)


class ControllerCase(unittest.TestCase):
    def setUp(self):
        from test import bootstrap

        self.kernel = bootstrap.bootstrap()
        self.kernel.console("service device start -i balor 0\n")
        self.controller = self.kernel.device.driver.connection
        self.fake = BudgetedFailingConnection()
        self.controller.connection = self.fake

    def tearDown(self):
        self.kernel()


class TestBackoff(ControllerCase):
    def test_backoff_doubles_to_cap_and_disables(self):
        slept = []
        with mock.patch.object(controller_mod.time, "sleep", slept.append):
            with self.assertRaises(ConnectionRefusedError):
                self.controller.connect_if_needed()
        self.assertEqual(self.fake.opens, controller_mod.CONNECT_ATTEMPTS)
        self.assertEqual(self.fake.allowed, [1])
        self.assertTrue(self.controller._disable_connect)
        expected = sum(
            min(0.3 * 2 ** (n - 1), 5.0)
            for n in range(1, controller_mod.CONNECT_ATTEMPTS)
        )
        self.assertAlmostEqual(sum(slept), expected, places=6)
        # Disabled: further automatic connects do not touch the board.
        self.controller.connection = self.fake
        with self.assertRaises(ConnectionRefusedError):
            self.controller.connect_if_needed()
        self.assertEqual(self.fake.opens, controller_mod.CONNECT_ATTEMPTS)

    def test_abort_during_backoff_stops_quickly(self):
        slept = []

        def sleep(t):
            slept.append(t)
            if len(slept) == 3:
                self.controller.abort_connect()

        with mock.patch.object(controller_mod.time, "sleep", sleep):
            self.controller.connect_if_needed()
        self.assertEqual(self.fake.opens, 1)
        self.assertEqual(len(slept), 3)
        self.assertFalse(self.controller.is_connecting)


class HalfAliveConnection(BudgetedFailingConnection):
    """Answers the serial number after each open, then stops accepting data."""

    def __init__(self):
        super().__init__()
        self.commands = 0

    def open(self, index=0):
        self.answered = False
        return super().open(index)

    def transact(self, index, packet):
        self.commands += 1
        if not self.answered and self.opened:
            self.answered = True
            return bytes(8)
        self.close(index)
        raise ConnectionError("write timed out")


class TestHalfAliveBoard(ControllerCase):
    def test_failure_after_serial_counts_as_attempt(self):
        fake = HalfAliveConnection()
        self.controller.connection = fake
        slept = []
        with mock.patch.object(controller_mod.time, "sleep", slept.append):
            with self.assertRaises(ConnectionRefusedError):
                self.controller.connect_if_needed()
        self.assertEqual(fake.opens, controller_mod.CONNECT_ATTEMPTS)
        self.assertTrue(self.controller.auto_connect_disabled)
        self.assertGreater(sum(slept), 20)  # backed off, not a tight loop


class TestReconnectForgetsListState(unittest.TestCase):
    def test_init_clears_stale_list_bookkeeping(self):
        from test import bootstrap

        kernel = bootstrap.bootstrap()
        try:
            kernel.console("service device start -i balor 0\n")
            kernel.device.mock = True
            controller = kernel.device.driver.connection
            # State left from a board that was power-cycled mid-trace.
            controller._list_executing = True
            controller._number_of_list_packets = 7
            controller.paused = True
            before = controller.connect_count
            controller.connect_if_needed()
            self.assertTrue(controller.connected)
            self.assertFalse(controller._list_executing)
            self.assertEqual(controller._number_of_list_packets, 0)
            self.assertFalse(controller.paused)
            self.assertEqual(controller.connect_count, before + 1)
        finally:
            kernel()


class TestProgramInterruptedByReconnect(unittest.TestCase):
    def setUp(self):
        from test import bootstrap

        self.kernel = bootstrap.bootstrap()
        self.kernel.console("service device start -i balor 0\n")
        self.kernel.device.mock = True
        self.controller = self.kernel.device.driver.connection
        self.controller.connect_if_needed()
        self.lists = []
        conn = self.controller.connection
        real_write = conn.write

        def write(index=0, packet=None):
            if len(packet) == 0xC00:
                self.lists.append(bytes(packet))
            return real_write(index, packet)

        conn.write = write
        self.warnings = []
        self.kernel.device.signal = lambda *a: self.warnings.append(a)

    def tearDown(self):
        self.kernel()

    def fill_list(self):
        for i in range(0x100):  # one full 0xC00 packet of jumps
            self.controller.list_jump(0x8000 + i, 0x8000)

    def test_lists_after_reinit_are_dropped(self):
        c = self.controller
        c.program_mode()
        self.fill_list()
        self.fill_list()
        sent = len(self.lists)
        self.assertGreaterEqual(sent, 1)
        self.assertFalse(c.program_interrupted)
        c._forget_list_state()  # what init_laser does after a reconnect
        self.fill_list()
        self.fill_list()
        c.rapid_mode()
        self.assertEqual(len(self.lists), sent)  # nothing more reached the board
        self.assertTrue(c.program_interrupted)
        self.assertTrue(any(w and w[0] == "warning" for w in self.warnings))
        # The driver's loop check stops the job.
        self.assertTrue(self.kernel.device.driver._abort_mission())

    def test_next_program_runs_normally(self):
        c = self.controller
        c.program_mode()
        self.fill_list()
        c._forget_list_state()
        self.fill_list()
        c.rapid_mode()
        self.assertTrue(c.program_interrupted)
        c.mode = controller_mod.DRIVER_STATE_RAPID
        before = len(self.lists)
        c.program_mode()
        self.assertFalse(c.program_interrupted)
        self.fill_list()
        self.fill_list()
        self.assertGreater(len(self.lists), before)

    def test_uninterrupted_program_sends_everything(self):
        c = self.controller
        c.program_mode()
        for _ in range(4):
            self.fill_list()
        c.rapid_mode()
        self.assertGreaterEqual(len(self.lists), 4)
        self.assertFalse(c.program_interrupted)


class TestSingleConnectLoop(ControllerCase):
    def test_second_thread_does_not_start_its_own_loop(self):
        entered = threading.Event()
        release = threading.Event()
        errors = []

        def sleep(t):
            entered.set()
            release.wait(5)

        def first():
            try:
                self.controller.connect_if_needed()
            except ConnectionRefusedError:
                pass

        with mock.patch.object(controller_mod.time, "sleep", sleep):
            t = threading.Thread(target=first)
            t.start()
            self.assertTrue(entered.wait(5))
            try:
                self.controller.connect_if_needed()
            except ConnectionRefusedError as e:
                errors.append(str(e))
            opens_while_blocked = self.fake.opens
            self.controller.abort_connect()
            release.set()
            t.join(5)
        self.assertEqual(errors, ["Another thread is connecting."])
        self.assertEqual(opens_while_blocked, 1)
        self.assertEqual(self.controller.send(CMD), (-1, -1, -1, -1))


class TestTraceDefault(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.path = os.path.join(self.dir, "usbtrace.log")

    def tearDown(self):
        if usbtrace._file is not None:
            usbtrace._file.close()
            usbtrace._file = None

    def test_default_path_used_when_env_unset(self):
        with mock.patch.multiple(usbtrace, _ENV=None, PATH=None, _file=None):
            usbtrace.set_default_path(self.path)
            self.assertTrue(usbtrace.enabled())
            usbtrace.event("OPEN", "x")
            usbtrace._file.close()
            usbtrace._file = None
            self.assertIn("OPEN x", open(self.path).read())

    def test_env_off_wins(self):
        with mock.patch.multiple(usbtrace, _ENV="off", PATH=None):
            usbtrace.set_default_path(self.path)
            self.assertFalse(usbtrace.enabled())

    def test_env_path_wins(self):
        with mock.patch.multiple(usbtrace, _ENV="/x/y.log", PATH="/x/y.log"):
            usbtrace.set_default_path(self.path)
            self.assertEqual(usbtrace.PATH, "/x/y.log")

    def test_large_file_rotated(self):
        with open(self.path, "w") as f:
            f.write("x" * 100)
        with mock.patch.multiple(usbtrace, PATH=self.path, _file=None, MAX_BYTES=10):
            usbtrace.event("OPEN", "y")
            usbtrace._file.close()
            usbtrace._file = None
        self.assertTrue(os.path.exists(self.path + ".1"))
        self.assertNotIn("xxxx", open(self.path).read())


if __name__ == "__main__":
    unittest.main()
