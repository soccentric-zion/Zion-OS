"""Tests for the parts of scripts/test-update.py that need no emulator."""
import importlib.util
import json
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

    def device(self, lines):
        """A device whose console and answers are given; host time 1000 is uptime 0."""
        d = object.__new__(update.Device)
        d.cpu = [(1000 + float(m[1]) + late, update.judge.Cpu(float(m[1]), int(m[2]), sum(map(int, m[3].split()))))
                 for m, late in zip(update.CPU_LINE.finditer(lines), (3, 0, 1))]
        d.kernel_t0, d.t0 = 990, 0
        return d

    def test_answers_use_the_clock_of_the_device(self):
        line = b"ZION-CPU %d.00 4 %d 0 0 0 0 0 0 0 end\r\n"
        d = self.device(line % (10, 0) + b"[   11.0] noise\r\n" + line % (20, 3990) + line % (30, 5990))
        self.assertEqual(3, len(d.cpu))
        self.assertEqual(12, d.uptime(1012))
        end = (1029, 0.1, True, "awaiting-reboot", 100)
        for asked, result in ((1011, "fail"), (1021, "not judged")):
            d.polls = [(asked, 7, True, "writing-rootfs", 10), end]
            self.assertEqual([result, "ok"], [c.result for c in d.answers("x")])

    def test_report_names_what_was_not_judged(self):
        with tempfile.TemporaryDirectory() as tmp:
            args = type("Args", (), {"debug_mask": [], "board": "kv260", "image": "x", "seed": 1})
            run = update.test_boot.Run(type("Lab", (), {"args": args, "image_dir": tmp, "work": Path(tmp)}))
            checks = [update.judge.Check("a", True, "", ""), update.judge.Check("b", None, "not judged: x", "G15")]
            run.boots = [{"name": "n", "title": "t", "seconds": 1, "checks": checks}]
            self.assertEqual(0, run.write())
            doc = json.loads((Path(tmp) / "report.json").read_text())
            self.assertEqual((True, 0, ["b"], []), (doc["passed"], doc["failed_checks"], doc["not_judged"], doc["gaps"]))
            self.assertEqual([(True, "ok"), (None, "not judged")], [(c["ok"], c["result"]) for c in doc["boots"][0]["checks"]])
            xml = (Path(tmp) / "report.xml").read_text()
            self.assertIn('<skipped message="not judged: x"', xml)
            self.assertNotIn("<failure", xml)


if __name__ == "__main__":
    unittest.main()
