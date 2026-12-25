#!/usr/bin/env python3
"""Tests of scripts/cve-report.py."""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "scripts/cve-report.py"


class CveReport(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        d = self.dir = Path(self.tmp.name)
        (d / "runtime-reverse").mkdir()
        (d / "runtime-reverse/libssl3").write_text("PN: openssl\nPV: 3.2\n")
        (d / "m").write_text("libssl3 k26 3.2\n")
        issue = {"scorev2": "0.0", "scorev3": "9.8", "vector": "NETWORK", "summary": ""}
        (d / "s.json").write_text(json.dumps({"package": [
            {"name": "openssl", "version": "3.2", "issue": [
                {"id": "CVE-1-1", "status": "Unpatched", **issue},
                {"id": "CVE-1-2", "status": "Patched", **issue},
                {"id": "CVE-1-3", "status": "Ignored", **issue}]},
            {"name": "openssl-native", "version": "3.2", "issue": [
                {"id": "CVE-1-4", "status": "Unpatched", **issue}]}]}))

    def run_it(self):
        d = self.dir
        return subprocess.run([sys.executable, SCRIPT, "--summary", d / "s.json", "--manifest", d / "m",
                               "--pkgdata", d, "--output", d / "o.json"], capture_output=True, text=True)

    def test_only_open_ones_of_the_image(self):
        r = self.run_it()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual([f["id"] for f in json.loads((self.dir / "o.json").read_text())["open"]], ["CVE-1-1"])
        self.assertIn("everything else: 1 open, 1 with", r.stdout)

    def test_unknown_package_is_an_error(self):
        (self.dir / "m").write_text("libssl3 k26 3.2\nghost k26 1\n")
        self.assertNotEqual(self.run_it().returncode, 0)

    def test_recipe_that_was_not_scanned_is_named(self):
        (self.dir / "runtime-reverse/bash").write_text("PN: bash\n")
        (self.dir / "m").write_text("libssl3 k26 3.2\nbash k26 5\n")
        self.assertIn("not checked: bash", self.run_it().stdout)


if __name__ == "__main__":
    unittest.main()
