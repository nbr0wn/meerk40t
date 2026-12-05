"""
Galvo trace and stop behaviour:
- Trace Bounds / Trace Hull with nothing selected trace all elements.
- abort() does not push a list packet at a board that is not ready, and
  releases a thread blocked in wait_ready().
- A USB drop while connected stops the trace, the running job and the queue.
"""

import struct
import threading
import time
import unittest
from unittest import mock

from meerk40t.balormk import controller as controller_mod
from meerk40t.balormk.livelightjob import LiveLightJob
from test import bootstrap


class Board:
    """Fake USB connection to an LMC board with a controllable READY bit."""

    def __init__(self, ready=True):
        self.ready = ready
        self.opened = True
        self.opens = 0
        self.lists = []
        self.commands = []
        self.drop = False
        self.drop_code = -4  # LIBUSB_ERROR_NO_DEVICE

    def is_open(self, index=0):
        return self.opened

    def open(self, index=0):
        self.opens += 1
        self.opened = True
        return index

    def close(self, index=0, reset=False):
        self.opened = False

    backend_error_code = None

    def _gone(self):
        # What USBConnection._fail does: record the libusb code, close.
        self.backend_error_code = self.drop_code
        self.opened = False
        raise ConnectionError("device gone")

    def transact(self, index, packet):
        if self.drop:
            self._gone()
        self.commands.append(struct.unpack("<H", packet[:2])[0])
        status = controller_mod.READY if self.ready else controller_mod.BUSY
        return struct.pack("<4H", 0, 0, 0, status)

    def write(self, index, packet):
        if self.drop:
            self._gone()
        if len(packet) == 0xC00:
            self.lists.append(bytes(packet))
        else:
            self.commands.append(struct.unpack("<H", packet[:2])[0])


class GalvoCase(unittest.TestCase):
    def setUp(self):
        self.kernel = bootstrap.bootstrap()
        self.kernel.console("service device start -i balor 0\n")
        self.device = self.kernel.device
        self.controller = self.device.driver.connection

    def tearDown(self):
        self.kernel()


class TestTraceWithoutSelection(GalvoCase):
    def setUp(self):
        super().setUp()
        self.jobs = []
        self.device.spooler.send = self.jobs.append
        self.kernel.console("element* delete\n")

    def add_rect(self, x, y, w, h):
        self.kernel.console(f"rect {x}mm {y}mm {w}mm {h}mm\n")

    def unselect_all(self):
        self.device.elements.set_emphasis(None)

    def traced_bbox(self):
        self.assertEqual(len(self.jobs), 1, "no light job was sent")
        job = self.jobs[0]
        self.assertIsInstance(job, LiveLightJob)
        from meerk40t.core.geomstr import Geomstr

        return Geomstr(job._geometry).bbox()

    def test_bounds_traces_all_elements_when_nothing_selected(self):
        self.add_rect(10, 10, 20, 20)
        self.add_rect(50, 40, 10, 10)
        self.unselect_all()
        self.kernel.console("box light\n")
        xmin, ymin, xmax, ymax = self.traced_bbox()
        expected = self.device.elements.elems()
        from meerk40t.core.node.node import Node

        ex = Node.union_bounds(list(expected), ignore_locked=False)
        self.assertAlmostEqual(xmin, ex[0], delta=1)
        self.assertAlmostEqual(ymax, ex[3], delta=1)

    def test_bounds_uses_selection_when_present(self):
        self.add_rect(10, 10, 20, 20)
        self.add_rect(50, 40, 10, 10)
        elems = list(self.device.elements.elems())
        self.device.elements.set_emphasis([elems[1]])
        self.kernel.console("box light\n")
        xmin, ymin, xmax, ymax = self.traced_bbox()
        b = elems[1].bounds
        self.assertAlmostEqual(xmin, b[0], delta=1)
        self.assertAlmostEqual(xmax, b[2], delta=1)

    def test_hull_traces_all_elements_when_nothing_selected(self):
        self.add_rect(10, 10, 20, 20)
        self.add_rect(50, 40, 10, 10)
        self.unselect_all()
        self.kernel.console("hull light\n")
        self.traced_bbox()

    def test_nothing_at_all_sends_nothing(self):
        self.unselect_all()
        self.kernel.console("box light\n")
        self.kernel.console("hull light\n")
        self.assertEqual(self.jobs, [])


class ControllerCase(GalvoCase):
    def setUp(self):
        super().setUp()
        self.board = Board()
        self.controller.connection = self.board
        self.controller._was_connected = True
        self.warnings = []
        real_signal = self.device.signal

        def signal(name, *args):
            if name == "warning":
                self.warnings.append(args)
            return real_signal(name, *args)

        self.device.signal = signal


class TestAbort(ControllerCase):
    def test_ready_board_gets_dummy_list(self):
        self.controller.abort()
        self.assertEqual(len(self.board.lists), 1)
        self.assertIn(controller_mod.StopExecute, self.board.commands)

    def test_busy_board_gets_no_list_packet(self):
        self.board.ready = False
        with mock.patch.object(controller_mod, "ABORT_READY_TIMEOUT", 0.05):
            t0 = time.monotonic()
            self.controller.abort()
        self.assertLess(time.monotonic() - t0, 1.0)
        self.assertEqual(self.board.lists, [])
        self.assertIn(controller_mod.StopExecute, self.board.commands)
        self.assertIn(controller_mod.ResetList, self.board.commands)
        self.assertFalse(self.controller._abort_event.is_set())

    def test_abort_releases_thread_blocked_in_wait_ready(self):
        c = self.controller
        self.board.ready = False
        c.light_mode()

        def trace():
            # More than one list of jumps: ending the first one blocks in
            # wait_ready while the board is not ready.
            for i in range(0x400):
                if self.stop_trace:
                    return
                c.list_jump(0x8000 + i, 0x8000)

        self.stop_trace = False
        t = threading.Thread(target=trace, daemon=True)
        t.start()
        time.sleep(0.2)
        self.assertTrue(t.is_alive())
        with mock.patch.object(controller_mod, "ABORT_READY_TIMEOUT", 0.05):
            c.abort()
        self.stop_trace = True
        t.join(2.0)
        self.assertFalse(t.is_alive(), "trace thread still blocked")
        self.assertEqual(self.board.lists, [])

    def test_abort_while_disconnected_does_not_reconnect(self):
        self.board.opened = False
        self.controller.abort()
        self.assertEqual(self.board.opens, 0)
        self.assertEqual(self.board.commands, [])


class TestConnectionLost(ControllerCase):
    def setUp(self):
        super().setUp()
        self.light = mock.Mock()
        self.device.job = self.light
        self.cleared = []
        self.device.spooler.clear_queue = lambda: self.cleared.append(True)

    def test_drop_stops_everything(self):
        self.board.drop = True
        with mock.patch.object(self.controller, "connect_if_needed"):
            self.controller.write_port()
        self.light.stop.assert_called_once()
        self.assertEqual(self.cleared, [True])
        self.assertTrue(self.device.driver._aborting)
        self.assertTrue(any(w[-1] == "Connection lost" for w in self.warnings))
        self.assertTrue(self.controller._abort_event.is_set())

    def test_drop_reported_once(self):
        self.board.drop = True
        with mock.patch.object(self.controller, "connect_if_needed"):
            self.controller.write_port()
            self.controller.write_port()
        self.light.stop.assert_called_once()

    def test_timeout_is_not_a_drop(self):
        # A write timeout resets and reconnects the board; it stays connected
        # as far as the user can tell, so nothing is stopped.
        self.board.drop = True
        self.board.drop_code = -7  # LIBUSB_ERROR_TIMEOUT
        with mock.patch.object(self.controller, "connect_if_needed"):
            self.controller.write_port()
        self.light.stop.assert_not_called()
        self.assertEqual(self.cleared, [])
        self.assertEqual(self.warnings, [])

    def test_io_error_is_a_drop(self):
        self.board.drop = True
        self.board.drop_code = -1  # LIBUSB_ERROR_IO
        with mock.patch.object(self.controller, "connect_if_needed"):
            self.controller.write_port()
        self.light.stop.assert_called_once()

    def test_failure_during_init_is_not_a_drop(self):
        self.board.drop = True
        self.controller._opening_thread = threading.get_ident()
        try:
            with mock.patch.object(self.controller, "connect_if_needed"):
                self.controller.write_port()
        finally:
            self.controller._opening_thread = None
        self.light.stop.assert_not_called()
        self.assertEqual(self.cleared, [])

    def test_explicit_disconnect_is_not_a_drop(self):
        self.controller.disconnect()
        self.light.stop.assert_not_called()
        self.assertFalse(self.controller._was_connected)

    def test_reconnect_clears_abort_event(self):
        self.controller._abort_event.set()
        self.controller._forget_list_state()
        self.assertFalse(self.controller._abort_event.is_set())


class TestLightJobStopAfterDrop(unittest.TestCase):
    def test_post_job_does_not_write_port_when_disconnected(self):
        import types

        con = mock.Mock()
        con.connected = False
        service = types.SimpleNamespace(redlight_preferred=False)
        service.signal = lambda *a: None
        service.kernel = mock.Mock()
        service.unlisten = lambda *a: None
        job = LiveLightJob.__new__(LiveLightJob)
        job.service = service
        job.listen = False
        job.time_started = time.time()
        job.runtime = 0
        job.redlight_job = mock.Mock()
        job._signal_mode = True
        job._connection = con
        driver = types.SimpleNamespace(service=types.SimpleNamespace())
        job.post_job(driver)
        con.abort.assert_called_once()
        con.write_port.assert_not_called()


if __name__ == "__main__":
    unittest.main()
