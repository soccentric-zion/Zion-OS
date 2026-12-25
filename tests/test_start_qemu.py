"""Tests for the start of the emulator in scripts/test-boot.py. Run with `make test-scripts`."""
import importlib.util
import unittest
from pathlib import Path

_spec = importlib.util.spec_from_file_location("test_boot", Path(__file__).resolve().parent.parent / "scripts/test-boot.py")
test_boot = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(test_boot)

HEAD = "Num       RefCount Protocol Flags    Type St Inode Path\n"
LISTENS = "0000000000000000: 00000002 00000000 00010000 0001 01 4512111{} qemu-rport-_pmu@0\n"
TALKS = "0000000000000000: 00000003 00000000 00000000 0001 03 4512112{} qemu-rport-_pmu@0\n"


class HalvesMissed(unittest.TestCase):
    def test_both_wait_for_the_other(self):     # as recorded from a silent start
        self.assertTrue(test_boot.halves_missed(HEAD + LISTENS.format(1) + LISTENS.format(2)))

    def test_any_other_silence_is_not_excused(self):
        for rows in ("", LISTENS.format(1), LISTENS.format(1) + TALKS.format(1), LISTENS.format(1) + LISTENS.format(2) + TALKS.format(1)):
            self.assertFalse(test_boot.halves_missed(HEAD + rows), rows)


if __name__ == "__main__":
    unittest.main()
