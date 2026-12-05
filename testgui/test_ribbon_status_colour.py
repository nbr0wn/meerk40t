import types
import unittest

import wx

from meerk40t.gui.ribbon import (
    _colour_key,
    button_background,
    button_labels,
    refresh_dynamic_label,
)


def button(desc):
    return types.SimpleNamespace(button_dict=desc)


class TestButtonBackground(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = wx.App(False)

    def test_no_background(self):
        self.assertIsNone(button_background(button({"label": "x"})))
        self.assertIsNone(button_background(button(None)))

    def test_callable_colour(self):
        c = button_background(button({"background": lambda: wx.Colour(1, 2, 3)}))
        self.assertEqual(c.Get(False), (1, 2, 3))

    def test_callable_returning_none_or_failing(self):
        self.assertIsNone(button_background(button({"background": lambda: None})))

        def broken():
            raise AttributeError

        self.assertIsNone(button_background(button({"background": broken})))

    def test_cache_key_changes_with_colour(self):
        self.assertIsNone(_colour_key(None))
        self.assertNotEqual(
            _colour_key(wx.Colour(0, 255, 0)), _colour_key(wx.Colour(255, 0, 0))
        )


class TestDynamicLabel(unittest.TestCase):
    def labelled(self, desc, label="Disconnected"):
        b = button(desc)
        b.label = label
        return b

    def test_label_follows_getter(self):
        state = ["disconnected"]
        labels = {"connected": "Connected", "disconnected": "Disconnected"}
        b = self.labelled({"dynamic_label": lambda: labels[state[0]]})
        self.assertFalse(refresh_dynamic_label(b))  # unchanged
        state[0] = "connected"
        self.assertTrue(refresh_dynamic_label(b))
        self.assertEqual(b.label, "Connected")
        state[0] = "disconnected"
        self.assertTrue(refresh_dynamic_label(b))
        self.assertEqual(b.label, "Disconnected")

    def test_no_getter_or_failing_getter_keeps_label(self):
        b = self.labelled({"label": "x"}, "x")
        self.assertFalse(refresh_dynamic_label(b))

        def broken():
            raise AttributeError

        b = self.labelled({"dynamic_label": broken}, "x")
        self.assertFalse(refresh_dynamic_label(b))
        self.assertEqual(b.label, "x")


class TestLabelVariants(unittest.TestCase):
    def test_variants_included_once(self):
        b = button({"label_variants": ["Connected", "Disconnected", ""]})
        b.label = "Connected"
        self.assertEqual(button_labels(b), ["Connected", "Disconnected"])

    def test_plain_button(self):
        b = button(None)
        b.label = "Arm"
        self.assertEqual(button_labels(b), ["Arm"])


if __name__ == "__main__":
    unittest.main()
