import os
import unittest

from fixbubble.control import SingleInstance, control_instance_pids, list_control_windows


class SingleInstanceTests(unittest.TestCase):
    def _name(self, suffix: str) -> str:
        return f"Local\\FixBubbleTest.{os.getpid()}.{id(self)}.{suffix}"

    def test_second_acquire_fails_until_release(self):
        name = self._name("a")
        first = SingleInstance(name)
        second = SingleInstance(name)
        self.assertTrue(first.acquire())
        self.assertTrue(first.held)
        self.assertFalse(second.acquire())
        self.assertFalse(second.held)
        first.release()
        self.assertFalse(first.held)
        self.assertTrue(second.acquire())
        second.release()

    def test_acquire_is_idempotent(self):
        guard = SingleInstance(self._name("b"))
        self.assertTrue(guard.acquire())
        self.assertTrue(guard.acquire())
        guard.release()
        guard.release()


class ControlWindowListTests(unittest.TestCase):
    def test_list_returns_int_hwnds_and_matching_pids(self):
        hwnds = list_control_windows()
        pids = control_instance_pids()
        self.assertIsInstance(hwnds, list)
        self.assertIsInstance(pids, list)
        self.assertTrue(all(isinstance(h, int) and h > 0 for h in hwnds))
        self.assertEqual(len(hwnds), len(pids))


if __name__ == "__main__":
    unittest.main()
