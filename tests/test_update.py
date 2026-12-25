"""Tests for the parts of scripts/test-update.py that need no emulator."""
import importlib.util
import tempfile
import unittest
from pathlib import Path

_spec = importlib.util.spec_from_file_location("test_update", Path(__file__).resolve().parent.parent / "scripts/test-update.py")
update = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(update)


def slot(name, **kw):
    return {"name": name, "os_version": "1.0.0", "health": "confirmed", "running": False, "next_boot": False} | kw


class FakeDevice:
    def __init__(self, *slots):
        self.slots = {s["name"]: s for s in slots}

    def wait_status(self, test, seconds, every=1.0):
        s = {"phase": "idle", "detail": "", "slots": self.slots}
        return test(s), s


class UpdateTest(unittest.TestCase):
    def test_damage_changes_one_byte(self):
        with tempfile.TemporaryDirectory() as tmp:
            a, b = Path(tmp) / "a.swu", Path(tmp) / "b.swu"
            a.write_bytes(bytes(range(256)) * 8)
            update.damage(a, b)
            self.assertEqual(1, sum(x != y for x, y in zip(a.read_bytes(), b.read_bytes(), strict=True)))

    def test_copy_to_another_filesystem(self):
        shm = Path("/dev/shm")
        with tempfile.TemporaryDirectory() as tmp:
            if not shm.is_dir() or shm.stat().st_dev == Path(tmp).stat().st_dev:
                self.skipTest("needs a second filesystem")
            with tempfile.TemporaryDirectory(dir=shm) as other:
                src, dst = Path(tmp) / "src", Path(other) / "dst"
                with open(src, "wb") as f:          # data, a hole, data
                    f.write(b"a" * 100_000)
                    f.seek(5_000_000)
                    f.write(b"b" * 100_000)
                    f.truncate(6_000_000)
                update.test_boot.copy_sparse(src, dst)
                self.assertEqual(src.read_bytes(), dst.read_bytes())
                self.assertLess(dst.stat().st_blocks * 512, 1_000_000)
                part = Path(other) / "part"
                update.test_boot.copy_sparse(src, part, 4_999_000, size=2_000)
                self.assertEqual(src.read_bytes()[4_999_000:5_001_000], part.read_bytes())

    def test_identity_files(self):
        for f in ("machine-id", "ssh/ssh_host_ed25519_key", "system/istate/hq-link.yaml", "webconfig/key.pem"):
            self.assertTrue(update.KEPT.match(f), f)
        for f in ("webconfig/config.db", "state/logs/x", "webconfig/setup-code"):
            self.assertFalse(update.KEPT.match(f), f)

    def untouched(self, *slots):
        t = object.__new__(update.Test)
        t.device, t.checks, t.t0, t.entry = FakeDevice(*slots), [], 0, {}
        t.untouched("x")
        return t.checks[0].ok

    def test_armed_slot_is_not_untouched(self):
        a = slot("a", running=True, next_boot=True)
        self.assertTrue(self.untouched(a, slot("b")))
        self.assertFalse(self.untouched(a, slot("b", next_boot=True)))
        self.assertFalse(self.untouched(a | {"next_boot": False}, slot("b", next_boot=True)))
        self.assertFalse(self.untouched(a | {"health": "trial"}, slot("b")))
        self.assertFalse(self.untouched())

    def written(self, slowest, missed):
        t = object.__new__(update.Test)
        t.checks, t.t0, t.entry = [], 0, {"notes": []}
        t.lab = type("Lab", (), {"args": type("Args", (), {"install_timeout": 1, "poll": 1})})

        class Device:
            slow, t0, kernel_t0 = [], 0, None

            def wait_status(self, test, seconds, every=1.0):
                self.slowest, self.missed = slowest, missed
                s = {"phase": "awaiting-reboot", "detail": "", "slots": {}}
                return test(s), s

        t.device = Device()
        t.written("x")
        return t.checks[0].ok

    def test_slow_or_missing_status_is_a_fault(self):
        self.assertTrue(self.written(4.9, 0))
        self.assertFalse(self.written(5.1, 0))
        self.assertFalse(self.written(1.0, 1))


if __name__ == "__main__":
    unittest.main()
