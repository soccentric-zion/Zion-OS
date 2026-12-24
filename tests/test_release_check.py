"""Tests for scripts/release-check.py against local git repositories."""
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "scripts/release-check.py"


def git(cwd, *args):
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args], cwd=cwd,
                          check=True, capture_output=True, text=True).stdout.strip()


class ReleaseCheckTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.repo("Zion-APU", {"a": "1"})
        apu = git(self.tmp / "Zion-APU", "rev-parse", "HEAD")
        self.inc = f'# Generated.\n# Zion-APU\nZION_SRCREV_apu = "{apu}"\n'
        self.meta = self.repo("meta-zion", {"conf/zion-release-revisions.inc": self.inc})
        self.os = self.repo("Zion-OS", {"kas/repos/meta-zion.yaml": "url: x\nbranch: master\n",
                                        "kas/repos/poky.yaml": f"url: x\n    commit: {'a' * 40}\n",
                                        ".gitignore": "kas/release.yaml\nmeta/\n"})

    def repo(self, name, files):
        """A work tree and a pushed bare remote <name>.git."""
        path = self.tmp / name
        path.mkdir()
        git(path, "init", "-q", "-b", "master")
        git(self.tmp, "init", "-q", "--bare", "-b", "master", f"{name}.git")
        git(path, "remote", "add", "origin", str(self.tmp / f"{name}.git"))
        self.commit(path, files)
        return path

    def commit(self, path, files, push=True):
        for f, text in files.items():
            (path / f).parent.mkdir(parents=True, exist_ok=True)
            (path / f).write_text(text)
        git(path, "add", "-A")
        git(path, "commit", "-qm", "c")
        if push:
            git(path, "push", "-q", "origin", "master")
        return git(path, "rev-parse", "HEAD")

    def run_check(self, *extra):
        return subprocess.run([sys.executable, str(SCRIPT), "--root", str(self.os), "--git-base", f"file://{self.tmp}",
                               *extra], capture_output=True, text=True)

    def refused(self, reason, *extra):
        r = self.run_check(*extra)
        self.assertEqual(1, r.returncode, r.stdout)
        self.assertIn(reason, r.stderr)
        self.assertFalse((self.os / "kas/release.yaml").exists())

    def test_clean_and_pushed_is_pinned(self):
        r = self.run_check()
        self.assertEqual(0, r.returncode, r.stderr)
        meta = git(self.meta, "rev-parse", "HEAD")
        self.assertIn(f"meta-zion={meta}", r.stdout)
        overlay = (self.os / "kas/release.yaml").read_text()
        self.assertIn(f"commit: {meta}", overlay)
        self.assertIn('ZION_RELEASE = "1"', overlay)

    def test_dirty_tree(self):
        (self.os / "x").write_text("x")
        self.refused("Zion-OS has uncommitted changes: x")

    def test_unpushed_commit(self):
        self.commit(self.os, {"x": "x"}, push=False)
        self.refused("Zion-OS commit")

    def test_dirty_local_layer(self):
        git(self.os, "clone", "-q", str(self.tmp / "meta-zion.git"), "meta/meta-zion")
        self.assertEqual(0, self.run_check().returncode)
        (self.os / "kas/release.yaml").unlink()
        (self.os / "meta/meta-zion/x").write_text("x")
        self.refused("meta/meta-zion has uncommitted changes")

    def test_unpushed_meta_revision(self):
        self.refused("meta-zion commit", "--meta-rev", self.commit(self.meta, {"x": "x"}, push=False))
        self.refused("full commit", "--meta-rev", "master")

    def test_component_not_pushed_or_not_fixed(self):
        rev = self.commit(self.tmp / "Zion-APU", {"a": "2"}, push=False)
        inc = "conf/zion-release-revisions.inc"
        self.commit(self.meta, {inc: f'# Zion-APU\nZION_SRCREV_apu = "{rev}"\n'})
        self.refused("Zion-APU revision")
        self.commit(self.meta, {inc: '# Zion-APU\nZION_SRCREV_apu = "${AUTOREV}"\n'})
        self.refused("not a commit")

    def test_unpinned_layer(self):
        self.commit(self.os, {"kas/repos/poky.yaml": "url: x\nbranch: master\n"})
        self.refused("poky.yaml is not pinned")


if __name__ == "__main__":
    unittest.main()
