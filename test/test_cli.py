import sys
import unittest
from unittest import mock

state = 0


class TestCommandLineInterface(unittest.TestCase):
    def test_cli(self):
        from meerk40t import main

        sys.argv = "meerk40t -Zpe quit".split(" ")
        # Keep the USB trace out of the real config directory.
        with mock.patch("meerk40t.balormk.usbtrace.set_default_path"):
            main.run()
