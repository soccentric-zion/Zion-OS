"""Tests for scripts/pack-swu.sh with a small root filesystem and throw-away keys."""
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "scripts/pack-swu.sh"
DESCRIPTION = """software = {
    version = "@@VERSION@@";
    hardware-compatibility = [ "@@HWREV@@" ];
    files:
        filename = "rootfs.ext4.gz";
        sha256 = "@@SHA256_ROOTFS@@";
        filename = "@@KERNEL@@";
        sha256 = "@@SHA256_KERNEL@@";
        filename = "@@DTB@@";
        sha256 = "@@SHA256_DTB@@";
        filename = "pre-install.sh";
        sha256 = "@@SHA256_PREINST@@";
        filename = "post-install.sh";
        sha256 = "@@SHA256_POSTINST@@";
}
"""


class PackTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        for f, text in {"Image": "k", "system.dtb": "d", "layer/swupdate/sw-description": DESCRIPTION,
                        "layer/swupdate/pre-install.sh": "a", "layer/swupdate/post-install.sh": "b",
                        "root/etc/hwrevision": "zion kr260-1.0\n",
                        "root/usr/lib/os-release": 'ID=zion\nVERSION="1.2.3"\nVERSION_ID="1.2.3"\n'}.items():
            (self.tmp / f).parent.mkdir(parents=True, exist_ok=True)
            (self.tmp / f).write_text(text)
        (self.tmp / "root/etc/os-release").symlink_to("../usr/lib/os-release")     # as in the image
        self.sh("/usr/sbin/mkfs.ext4", "-q", "-d", "root", "rootfs.ext4", "4M")
        pub = self.tmp / "layer/recipes-swupdate/zion-swupdate-config/files/swupdate-public.pem"
        pub.parent.mkdir(parents=True)
        self.sh("openssl", "genrsa", "-out", "key.pem", "2048")
        self.sh("openssl", "pkey", "-in", "key.pem", "-pubout", "-out", str(pub))

    def sh(self, *cmd):
        subprocess.run(cmd, cwd=self.tmp, check=True, capture_output=True)

    def pack(self, version="1.2.3", **env):
        return subprocess.run(["bash", str(SCRIPT), "rootfs.ext4", "Image", "system.dtb", "layer", version, "work", "out.swu"],
                              cwd=self.tmp, env=os.environ | env, capture_output=True, text=True)

    def test_version_and_board_come_from_the_image(self):
        r = self.pack(SWU_KEY="key.pem")
        self.assertEqual(0, r.returncode, r.stderr)
        text = (self.tmp / "work/sw-description").read_text()
        self.assertIn('version = "1.2.3"', text)
        self.assertIn('[ "kr260-1.0" ]', text)
        names = subprocess.run(["cpio", "-it", "--quiet"], input=(self.tmp / "out.swu").read_bytes(), capture_output=True).stdout.decode().split()
        self.assertEqual(["sw-description", "sw-description.sig"], names[:2])
        self.sh("openssl", "dgst", "-sha256", "-prverify", "key.pem", "-signature", "work/sw-description.sig", "work/sw-description")

    def test_other_version_is_refused(self):
        r = self.pack("1.2.4", SWU_KEY="key.pem")
        self.assertEqual(1, r.returncode)
        self.assertIn("the image is version '1.2.3', not '1.2.4'", r.stderr)

    def test_release_must_be_signed(self):
        self.assertEqual(0, self.pack().returncode)
        r = self.pack(ZION_RELEASE="1")
        self.assertEqual(1, r.returncode)
        self.assertIn("a release must be signed", r.stderr)

    def test_wrong_key_is_refused(self):
        self.sh("openssl", "genrsa", "-out", "other.pem", "2048")
        self.assertIn("does not match the public key", self.pack(SWU_KEY="other.pem").stderr)


if __name__ == "__main__":
    unittest.main()
