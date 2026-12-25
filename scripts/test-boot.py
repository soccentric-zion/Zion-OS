#!/usr/bin/env python3
"""Boot a built Zion image in Xilinx QEMU and fail on any fault.

Called by `make test-boot`. Needs only python3, Docker and the kas container
image; the build directory is mounted read-only and never changed.

The production image has no usable login, so the test works on a scratch copy
of the image with ONE addition: the systemd unit zion-boottest.service and its
script (scripts/boottest/). It writes a report to the scratch disk, which is
read back after the device has powered off. The web interface is used from outside,
over the emulated network, with the setup code from the serial console. The image that ships must not
contain it; the test checks that first.

QEMU does not prove Wi-Fi, CAN, GNSS, the watchdog, real SD cards or real power
loss: killing QEMU loses what the guest had not written yet, but a real card can
also lose or tear what it had acknowledged.
"""
import argparse
import bz2
import errno
import json
import os
import random
import re
import secrets
import select
import shlex
import shutil
import signal
import struct
import subprocess
import sys
import threading
import time
import xml.etree.ElementTree as ET
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE / "boottest"))
import judge  # noqa: E402

ROOT = HERE.parent
UNIT_DIR = "/usr/lib/systemd/system"
SECTOR = 512
MARKER = re.compile(rb"ZION-BOOT-TEST report=(\d+) root=(/dev/\S+)[\r\n]")
READY = re.compile(rb"ZION-BOOT-TEST ready=\d+[\r\n]")
SETUP_CODE = re.compile(rb"[Ss]etup code:\s*([0-9A-Za-z-]{6,})[\r\n]")
# A kernel log line that carries another one, which carries another one: something
# writes to the kernel log what it reads from it. The device never gets out of that.
LOOP = re.compile(rb"\[ *\d+\.\d+\] [\w.-]+(\[\d+\])?: \[ *\d+\.\d+\] ([\w.-]+)(?:\[\d+\])?: (?:<\d+>)?\[ *\d+\.\d+\] ")
DEAD = re.compile(rb"Kernel panic[^\r\n]*|You are in emergency mode|Give root password for maintenance"
                  rb"|VFS: Unable to mount root[^\r\n]*|Wrong Image Format[^\r\n]*")


class TestError(Exception):
    """The test could not do its job (as opposed to: the image has a fault)."""


def say(msg):
    print(msg, flush=True)


# -- image files ----------------------------------------------------------------
def machine_of(board):
    cfg = ROOT / "kas/boards" / f"{board}.yaml"
    m = re.search(r"^machine:\s*(\S+)", cfg.read_text(), re.M) if cfg.is_file() else None
    if not m:
        raise TestError(f"no board '{board}' in kas/boards/")
    return m[1]


def read_conf(path):
    conf = {}
    for line in path.read_text().splitlines():
        key, sep, value = line.partition(" =")
        if sep:
            conf[key.strip()] = value.strip()
    return conf


def copy_sparse(src, dst, src_offset=0, dst_offset=0, size=None):
    """Copy a range of src into dst; holes in src are skipped (dst must be zero there)."""
    with open(src, "rb") as s, open(dst, "r+b" if os.path.exists(dst) else "w+b") as d:
        end, pos = src_offset + (size or os.fstat(s.fileno()).st_size - src_offset), src_offset
        while pos < end:
            try:
                start = os.lseek(s.fileno(), pos, os.SEEK_DATA)
            except OSError:         # only a hole is left
                break
            pos = min(os.lseek(s.fileno(), start, os.SEEK_HOLE), end)
            while start < pos:
                count, to = min(pos - start, 1 << 30), start - src_offset + dst_offset
                try:
                    n = os.copy_file_range(s.fileno(), d.fileno(), count, start, to)
                except OSError as e:
                    if e.errno != errno.EXDEV:
                        raise
                    os.lseek(d.fileno(), to, os.SEEK_SET)       # another filesystem
                    n = os.sendfile(d.fileno(), s.fileno(), start, count)
                if n == 0:
                    raise TestError(f"short copy of {src}")
                start += n
        d.truncate(max(os.fstat(d.fileno()).st_size, dst_offset + end - src_offset))


def unpack_bz2(src, dst):
    zero = bytes(1 << 20)
    with bz2.open(src, "rb") as s, open(dst, "wb") as d:
        while chunk := s.read(1 << 20):
            if chunk == zero[:len(chunk)]:
                d.seek(len(chunk), os.SEEK_CUR)
            else:
                d.write(chunk)
        d.truncate()


def partitions(disk):
    """{number: (offset, size)} in bytes, from GPT or MBR."""
    with open(disk, "rb") as f:
        mbr = f.read(SECTOR)
        hdr = f.read(SECTOR)
        parts = {}
        if hdr[:8] == b"EFI PART":
            lba, count, size = struct.unpack_from("<QII", hdr, 72)
            f.seek(lba * SECTOR)
            table = f.read(count * size)
            for i in range(count):
                e = table[i * size:(i + 1) * size]
                if e[:16] != bytes(16):
                    first, last = struct.unpack_from("<QQ", e, 32)
                    parts[i + 1] = (first * SECTOR, (last - first + 1) * SECTOR)
        elif mbr[510:] == b"\x55\xaa":
            for i in range(4):
                first, count = struct.unpack_from("<II", mbr, 446 + 16 * i + 8)
                if count:
                    parts[i + 1] = (first * SECTOR, count * SECTOR)
    if len(parts) < 3:
        raise TestError(f"no A/B partition table in {disk}")
    return parts


class Lab:
    """The scratch directory and the container tools that work on it."""

    def __init__(self, args):
        self.args = args
        self.image_dir = Path(args.image_dir).resolve()
        self.machine = machine_of(args.board)
        self.prefix = f"{args.image}-{self.machine}.rootfs"
        conf = self.image_dir / f"{self.prefix}.qemuboot.conf"
        if not conf.is_file():
            raise TestError(f"no built {args.board} image: {conf} not found. "
                            f"Run 'make image {args.board}' or set IMAGE_DIR=")
        self.conf = read_conf(conf)
        # QEMU comes from a build tree. Native tools are linked for the kas
        # container, where the build directory is always /build.
        inside = self.image_dir.parents[3] if self.image_dir.parts[-4:-1] == ("tmp", "deploy", "images") else None
        self.bindir = os.path.normpath(f"/build/tmp/deploy/images/{self.machine}/{self.conf['staging_bindir_native']}")
        qemu = Path(self.bindir.removeprefix("/build/")) / self.conf["qb_system_name"]
        trees = [Path(t).resolve() for t in (inside, args.build_dir, ROOT / "build") if t]
        self.build = next((t for t in trees if (t / qemu).is_file()), None)
        if not self.build:
            raise TestError(f"IMAGE_DIR has no QEMU next to it. Set BUILD_DIR= to a build tree where {args.board} was "
                            f"built; tried {', '.join(map(str, dict.fromkeys(trees)))}")
        self.layer = Path(args.layer or self.build.parent / "meta/meta-zion")
        self.guest_dir = "/images"
        self.work = Path(args.work or ROOT / "test-boot" / args.board).resolve()
        self.work.mkdir(parents=True, exist_ok=True)
        for old in ("master.img", "disk.img"):
            (self.work / old).unlink(missing_ok=True)
        for old in list(self.work.glob("boot-*")):
            shutil.rmtree(old) if old.is_dir() else old.unlink()
        self.name = f"{args.name_prefix}test-boot-{os.getpid()}"
        self.disk = self.work / "disk.img"
        self.token = secrets.token_hex(4)
        self.password = secrets.token_hex(12)
        self.hostname = "zion-" + secrets.token_hex(3)

    def docker(self, *cmd, name=None, stdin=False):
        return ["docker", "run", "--rm", *(["-i"] if stdin else []), "--name", name or self.name + "-tool",
                "--network", "none", "--user", f"{os.getuid()}:{os.getgid()}", "-e", "TMPDIR=/tmp",
                "-v", f"{self.build}:/build:ro", "-v", f"{self.image_dir}:/images:ro", "-v", f"{self.work}:/w",
                "-v", f"{HERE / 'boottest'}:/inject:ro", "--entrypoint", cmd[0], self.args.kas_image, *cmd[1:]]

    def tool(self, *cmd, ok=(0,)):
        r = subprocess.run(self.docker(*cmd), capture_output=True, text=True)
        if r.returncode not in ok:
            raise TestError(f"{cmd[0]} failed: {(r.stderr or r.stdout).strip()[-400:]}")
        return r.stdout + r.stderr

    def debugfs(self, img, part, commands, write=False):
        script = self.work / "debugfs.cmd"
        script.write_text("\n".join(commands) + "\n")
        where = f"/w/{img}?offset={self.parts[part][0]}" if part else f"/w/{img}"
        return self.tool("debugfs", *(["-w"] if write else []), "-f", "/w/debugfs.cmd", where)

    # -- the image under test -------------------------------------------------------
    def prepare(self):
        master = self.work / "master.img"
        base = self.image_dir / self.prefix
        for ext in (".wic", ".wic.qemu-sd", ".wic.bz2"):
            src = Path(str(base) + ext)
            if src.is_file():
                break
        else:
            raise TestError(f"no {base}.wic, .wic.qemu-sd or .wic.bz2")
        say(f"image      {src.resolve()}")
        if ext == ".wic.bz2":
            unpack_bz2(src, master)
        else:
            copy_sparse(src, master)
        card = self.args.card_gib << 30
        if card & (card - 1) or card < master.stat().st_size:
            raise TestError("--card-gib must be a power of two and larger than the image")
        os.truncate(master, card)       # flashed onto a card larger than the image
        self.parts = partitions(master)
        if "File not found" not in self.debugfs("master.img", 2, ["stat /zion-boottest"]) or \
                "File not found" not in self.debugfs("master.img", 2, [f"stat {UNIT_DIR}/zion-boottest.service"]):
            raise TestError("the image already contains the boot test probe. It must never ship: rebuild it")
        scripts = []
        if self.args.slot_switch:
            for f in ("pre-install.sh", "post-install.sh"):
                if not (self.layer / "swupdate" / f).is_file():
                    raise TestError(f"--slot-switch needs {self.layer}/swupdate/{f}; set ZION_LAYER=")
                shutil.copyfile(self.layer / "swupdate" / f, self.work / f)
                scripts.append(f"write /w/{f} /zion-boottest/{f}")
        for unit in self.args.debug_mask:
            if not re.fullmatch(r"[\w@.\\-]+\.\w+", unit):
                raise TestError(f"not a unit name: {unit}")
            scripts += [f"rm /etc/systemd/system/{unit}", f"symlink /etc/systemd/system/{unit} /dev/null"]
        self.inject(master, 2, scripts)
        if self.args.slot_switch:
            ext4 = Path(str(base) + ".ext4")
            if not ext4.is_file():
                raise TestError(f"--slot-switch needs {ext4}")
            if ext4.stat().st_size > self.parts[3][1]:
                raise TestError(f"{ext4} does not fit in partition 3")
            off, _ = self.parts[3]
            copy_sparse(ext4, master, dst_offset=off)
            # Unlabelled, as swupdate leaves it: naming the slot is post-install.sh's job.
            self.inject(master, 3)
        say("NOTE       this is a scratch copy with ONE addition, the test-only unit zion-boottest.service."
            " The shipped image does not contain it.")
        for unit in self.args.debug_mask:
            say(f"DEBUG      {unit} is masked in the copy: this run can only end in FAIL")

    def plan(self, actions):
        a = self.args
        (self.work / "plan").write_text(
            f"MAX_WAIT={a.max_wait}\nSETTLE={a.settle}\nACTIONS='{' '.join(actions)}'\nBOOT={self.token}\n")

    def inject(self, img, part, extra=()):
        self.plan(())
        out = self.debugfs(img.name, part, [
            "mkdir /zion-boottest",
            "write /inject/guest.sh /zion-boottest/guest.sh",
            "write /w/plan /zion-boottest/plan",
            f"write /inject/zion-boottest.service {UNIT_DIR}/zion-boottest.service",
            f"symlink {UNIT_DIR}/multi-user.target.wants/zion-boottest.service ../zion-boottest.service",
            f"stat {UNIT_DIR}/multi-user.target.wants/zion-boottest.service", *extra], write=True)
        if "Type: symlink" not in out:
            raise TestError(f"could not add the test unit to partition {part}: {out[-400:]}")

    def fresh_disk(self):
        self.disk.unlink(missing_ok=True)
        copy_sparse(self.work / "master.img", self.disk)

    def set_actions(self, part, actions):
        """Only on a cleanly unmounted disk."""
        self.plan(actions)
        self.debugfs("disk.img", part, ["rm /zion-boottest/plan", "write /w/plan /zion-boottest/plan"], write=True)

    # -- QEMU -----------------------------------------------------------------------
    def qemu_args(self):
        c = self.conf
        opt = c["qb_opt_append"]
        # Flash and EEPROM contents are opened for writing: give QEMU copies.
        for name in re.findall(r"filename=@DEPLOY_DIR_IMAGE@/([\w.-]+)", opt):
            shutil.copyfile(self.image_dir / name, self.work / name)
            opt = opt.replace(f"filename=@DEPLOY_DIR_IMAGE@/{name}", f"filename=/w/{name}")
        opt = opt.replace("@DEPLOY_DIR_IMAGE@", self.guest_dir).replace("mon:stdio", "stdio")
        net = c["qb_network_device"].replace("@MAC@", "52:54:00:5a:49:4f")
        drive = c["qb_rootfs_opt"].replace("@ROOTFS@", "/w/disk.img")
        return ([f"{self.bindir}/{c['qb_system_name']}"] + shlex.split(f"{c['qb_machine']} {c['qb_mem']}")
                + ["-hw-dtb", f"{self.guest_dir}/{c['qb_dtb']}"] + shlex.split(net)
                + ["-netdev", "user,id=net0,hostfwd=tcp:127.0.0.1:18080-:80,"
                   "hostfwd=tcp:127.0.0.1:18443-:8443", "-display", "none"]
                + shlex.split(drive) + shlex.split(opt))

    def operator(self, actions, console):
        """Use the web interface from outside, then let the device go on."""
        codes = SETUP_CODE.findall(console)
        req = {"user": "boottest", "password": self.password, "hostname": self.hostname, "actions": list(actions),
               "setup_code": codes[-1].decode() if codes else ""}
        try:
            r = subprocess.run(["docker", "exec", "-i", self.name, "python3", "/inject/client.py"], input=json.dumps(req),
                               capture_output=True, text=True, timeout=200)
            if r.returncode:
                raise TestError(f"client.py failed: {r.stderr.strip()[-300:]}")
            probes = json.loads(r.stdout)
        except subprocess.TimeoutExpired:
            probes = {}
        probes["console_setup_code"] = req["setup_code"]
        if "admin" in actions:
            probes["hostname_wanted"] = self.hostname
        subprocess.run(["docker", "exec", "-d", self.name, "python3", "/inject/client.py", "--done", self.token], capture_output=True)
        return probes

    def kill(self):
        subprocess.run(["docker", "kill", self.name], capture_output=True)

    def start_qemu(self):
        """Start the emulator. Its two halves (APU and PMU) meet on a socket, which the
        first one creates. Started in the same instant both create it, and both wait for the
        other for ever, before anything of the image runs. Only then start it again."""
        for attempt in range(3):
            proc = subprocess.Popen(self.docker("python3", *self.qemu_args(), name=self.name, stdin=True),
                                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            if attempt == 2 or select.select([proc.stdout], [], [], 20)[0]:
                return proc
            sockets = subprocess.run(["docker", "exec", self.name, "cat", "/proc/net/unix"], capture_output=True, text=True).stdout
            if not halves_missed(sockets) or select.select([proc.stdout], [], [], 0)[0]:
                return proc
            say("NOTE       the two halves of the emulator missed each other; nothing of the image has run. Starting it again.")
            self.kill()
            proc.wait()

    def boot(self, label, actions=(), cut_after=None):
        """Run the device once. Returns a dict; raises nothing for device faults."""
        log_path = self.work / f"boot-{label}.console.log"
        t0 = time.monotonic()
        proc = self.start_qemu()
        res = {"label": label, "console": str(log_path), "report": None, "root": None, "error": None, "probes": None, "flood": False}
        # In a thread, so that the console is still read: the device would stand
        # still once the pipe is full, and a flood would go unseen.
        op, op_errors = None, []
        def operate(console):
            try:
                res["probes"] = self.operator(actions, console)
            except Exception as e:
                op_errors.append(e)
        buf, kernel, reported, loops = b"", None, None, 0
        loads = [os.getloadavg()[0]]
        try:
            with open(log_path, "wb", 0) as log:
                while True:
                    now = time.monotonic()
                    if op_errors:
                        raise op_errors[0]
                    if now - t0 > 5 * len(loads):
                        loads.append(os.getloadavg()[0])
                    if cut_after is not None and kernel and now - kernel >= cut_after:
                        return res
                    if reported and now - reported > 90:
                        res["error"] = "did not power off within 90 s"
                        return res
                    if not reported and now - t0 > self.args.timeout:
                        res["error"] = f"no report after {self.args.timeout} s; last console line: {last_line(buf)}"
                        return res
                    if not select.select([proc.stdout], [], [], 0.2)[0]:
                        continue
                    data = os.read(proc.stdout.fileno(), 65536)
                    if not data:
                        if not reported:
                            res["error"] = f"QEMU stopped early: {last_line(buf)}"
                        return res
                    log.write(data)
                    buf += data
                    loops += len(LOOP.findall(data))
                    if loops >= 50:
                        who = LOOP.search(buf)
                        res["flood"] = True
                        res["error"] = (f"log flood: '{who[2].decode() if who else '?'}' copies the kernel log back into itself; "
                                        f"stopped the run ({len(buf) // 1024} KiB on the console)")
                        return res
                    if not kernel and b"Starting kernel" in buf:
                        kernel = now
                    if op is None and READY.search(buf):
                        op = threading.Thread(target=operate, args=(buf,), daemon=True)
                        op.start()
                    if not reported and (m := MARKER.search(buf)):
                        reported = now
                        res["report"], res["root"] = int(m[1]), m[2].decode()
                    if reported and re.search(rb"reboot: (Power down|System halted)", buf):
                        return res
                    if not reported and (m := DEAD.search(buf)):
                        res["error"] = m[0].decode(errors="replace")
                        return res
        finally:
            self.kill()
            proc.wait()
            if op:
                op.join(30)
            res["host"] = {"cpus": os.cpu_count(), "load_mean": round(sum(loads) / len(loads), 1), "load_max": round(max(loads), 1)}
            res["seconds"] = round(time.monotonic() - t0, 1)
            res["kernel_seconds"] = round(time.monotonic() - kernel, 1) if kernel else None

    def collect(self, res, root_part):
        """Read the report back from the powered-off disk; (None, partition) without one."""
        part = int(re.search(r"(\d+)$", res["root"])[1]) if res["root"] else root_part
        out = self.work / f"boot-{res['label']}"
        out.mkdir()
        img, where = "disk.img", part
        if res["error"]:        # not unmounted cleanly: replay the journal, on a copy of the partition
            img, where = "part.img", None
            copy_sparse(self.disk, self.work / img, self.parts[part][0], size=self.parts[part][1])
            self.tool("e2fsck", "-fy", f"/w/{img}", ok=(0, 1, 2))
        if not res["report"]:   # no complete report: take what there is, it often says why
            seen = re.findall(r"report-(\d+)", self.debugfs(img, where, ["ls /zion-boottest"]))
            if not seen:
                return None, part
            res["report"] = max(map(int, seen))
        self.debugfs(img, where, [f"rdump /zion-boottest/report-{res['report']} /w/{out.name}"])
        (self.work / "part.img").unlink(missing_ok=True)
        files = [f for f in out.rglob("*") if f.is_file()]
        if not files and res["error"]:
            return None, part
        if not files:
            raise TestError("the report could not be read back from the scratch disk")
        probes = {f.name: f.read_text(errors="replace") for f in files} | (res["probes"] or {})
        for name, text in (res["probes"] or {}).items():     # what the operator saw, next to what the device saw
            (out / f"report-{res['report']}" / name).write_text(text)
        return judge.Report(probes), part

    def look_at_disk(self, root_part):
        """Facts from the disk of a run that was stopped, for judge.from_outside."""
        parts = partitions(self.disk)
        facts = {"size": self.disk.stat().st_size, "parts": parts, "labels": {}}
        with open(self.disk, "rb") as f:
            f.seek(SECTOR)
            hdr = f.read(SECTOR)
            facts["table"] = "gpt" if hdr[:8] == b"EFI PART" else "dos"
            for num, (start, _) in parts.items():
                names = []
                if facts["table"] == "gpt":
                    lba, _, size = struct.unpack_from("<QII", hdr, 72)
                    f.seek(lba * SECTOR + (num - 1) * size + 56)
                    names.append(f.read(72).decode("utf-16-le", "replace").rstrip("\0"))
                f.seek(start)
                block = f.read(2048)
                if block[1080:1082] == b"\x53\xef":
                    names.append(block[1144:1160].rstrip(b"\0").decode(errors="replace"))
                elif block[82:87] == b"FAT32":
                    names.append(block[71:82].decode(errors="replace").strip().lower())
                facts["labels"][num] = names
        img = self.work / "part.img"
        copy_sparse(self.disk, img, parts[root_part][0], size=parts[root_part][1])
        self.tool("e2fsck", "-fy", f"/w/{img.name}", ok=(0, 1, 2))
        facts["shadow"] = self.debugfs(img.name, None, ["cat /etc/shadow"])
        facts["sockets"] = self.debugfs(img.name, None, ["ls -p /etc/systemd/system/sockets.target.wants"])
        img.unlink()
        return facts

    def fsck(self):
        """Offline check of the filesystems after a clean shutdown."""
        parts = partitions(self.disk)
        out = []
        for num in sorted(parts):
            with open(self.disk, "rb") as f:
                f.seek(parts[num][0] + 1024 + 56)
                if f.read(2) != b"\x53\xef":
                    continue
            r = subprocess.run(self.docker("e2fsck", "-fn", f"/w/disk.img?offset={parts[num][0]}"),
                               capture_output=True, text=True)
            errs = [l for l in r.stdout.splitlines()[1:] if l and not l.startswith(("Pass ", "/w/"))]
            out.append(judge.Check(f"fsck.p{num}", r.returncode == 0,
                                   "" if r.returncode == 0 else f"partition {num} has errors: {'; '.join(errs[:2])[:200]}", ""))
        return out


def halves_missed(unix_sockets):
    """/proc/net/unix of the emulator: both halves listen on the socket and neither has called."""
    rows = [r.split() for r in unix_sockets.splitlines() if "/qemu-rport-" in r or " qemu-rport-" in r]
    listening = [r for r in rows if r[3] == "00010000"]
    return len(listening) >= 2 and len(rows) == len(listening)


def last_line(buf):
    lines = [l for l in buf.decode(errors="replace").replace("\r", "\n").split("\n") if l.strip() and "ZION-CPU" not in l]
    return lines[-1].strip()[:160] if lines else "(none)"


# -- the runs ---------------------------------------------------------------------
class Run:
    def __init__(self, lab):
        self.lab = lab
        self.boots = []

    def one(self, label, actions, title, first=None, root_part=2):
        """Boot, collect, judge. Returns the report, or None when there is none."""
        lab, a = self.lab, self.lab.args
        res = lab.boot(label, actions)
        checks = [judge.Check("boot.completes", not res["error"], res["error"] or "", "")]
        report = None
        report, part = lab.collect(res, root_part)
        host = res["host"]
        # Half of the CPUs are usually the second threads of the other half.
        busy = host["load_mean"] > host["cpus"] / 2
        load = f"host load {host['load_mean']} (highest {host['load_max']}) on {host['cpus']} CPUs"
        notes = [load + (": overloaded, timings are UNRELIABLE" if busy else "")]
        if report:
            checks.append(judge.Check("boot.slot", part == root_part,
                                      "" if part == root_part else f"booted partition {part}, not {root_part}", ""))
            j = judge.Judge(report, image=a.image.rsplit("-", 1)[-1], board=a.board,
                            budget=a.boot_budget, root_part=root_part,
                            overload=load if busy else "")
            checks += j.run(actions)
            notes += j.notes
            if first:
                checks += judge.same_device(first, report, lab.hostname)
            if "arm-slot-b" in actions:
                ok = report.rc("arm_slot_b") == 0
                checks.append(judge.Check("slot.switch_scripts", ok, "" if ok else "the update scripts failed: "
                                          + (report.lines("arm_slot_b") or ["no output"])[-1], ""))
            if "await-confirm" in actions:
                ok = "confirmed=true" in report.text("boot_state")
                checks.append(judge.Check("slot.confirmed", ok, "" if ok else
                                          "the healthy new slot was not confirmed within 150 s", ""))
            if not res["error"]:
                checks += lab.fsck()
        if res["error"]:
            # Stopped early: the rest of what is wrong must not hide behind that.
            known = {c.name for c in checks}
            with open(res["console"], errors="replace") as f:
                console = f.read()
            checks += [c for c in judge.from_outside(console, lab.look_at_disk(root_part), a.image.rsplit("-", 1)[-1])
                       if c.name not in known]
            notes.append("stopped early: judged from the console, the disk and the part of the report that was written")
        self.boots.append({"name": label, "title": title, "seconds": res["seconds"],
                           "console": res["console"], "raw": str(lab.work / f"boot-{label}/report-{res['report']}") if report else "", "host": host,
                           "timings_reliable": not busy, "notes": notes, "checks": checks})
        bad = [c for c in checks if not c.ok]
        say(f"\n== {title}: {len(checks) - len(bad)} passed, {len(bad)} failed ({res['seconds']:.0f} s)")
        for c in bad:
            say(f"  FAIL {c.gap or '-':4} {c.name}: {c.reason}")
        for n in notes:
            say(f"  note      {n}")
        return report if not res["error"] else None

    def skipped(self, label, title, why):
        self.boots.append({"name": label, "title": title, "seconds": 0, "console": "",
                           "checks": [judge.Check("boot.completes", False, why, "")]})
        say(f"\n== {title}\n  FAIL -    boot.completes: {why}")

    def everything(self):
        lab, a = self.lab, self.lab.args
        lab.fresh_disk()
        actions = ["admin"] + (["arm-slot-b"] if a.slot_switch and not a.reboot else [])
        lab.set_actions(2, actions)
        first = self.one("first", actions, "first boot")
        for i in range(1, a.reboot + 1):
            title = f"power cycle {i} of {a.reboot}"
            if not first:
                self.skipped(f"cycle{i}", title, "not run: the boot before it did not finish")
                break
            actions = ["verify"] + (["arm-slot-b"] if a.slot_switch and i == a.reboot else [])
            lab.set_actions(2, actions)
            if not self.one(f"cycle{i}", actions, title, first):
                first = None
        if a.slot_switch:
            if first:
                actions = ["verify", "await-confirm"]
                lab.set_actions(3, actions)
                self.one("slot-b", actions, "slot b after an update", first, root_part=3)
            else:
                self.skipped("slot-b", "slot b after an update", "not run: the boot before it did not finish")
        rng = random.Random(a.seed)
        for i in range(1, a.power_cut + 1):
            cut = a.cut_at if a.cut_at is not None else rng.uniform(1, a.cut_window)
            lab.fresh_disk()
            res = lab.boot(f"cut{i}-killed", cut_after=cut)
            title = f"boot after power cut {i} of {a.power_cut}, {cut:.1f} s into the first boot"
            if res["error"] or res["report"]:
                self.skipped(f"cut{i}", title, res["error"] or "the boot had already finished; lower --cut-window")
                continue
            self.one(f"cut{i}", [], title)

    def write(self, **extra):
        if self.lab.args.debug_mask:
            self.skipped("debug", "debug run", "units were masked: " + " ".join(self.lab.args.debug_mask))
        lab = self.lab
        failed = sum(c.result == "fail" for b in self.boots for c in b["checks"])
        open_ = [c.name for b in self.boots for c in b["checks"] if c.result == "not judged"]
        gaps = sorted({c.gap for b in self.boots for c in b["checks"] if c.result == "fail" and c.gap})
        doc = {"board": lab.args.board, "image": lab.args.image, "image_dir": str(lab.image_dir), "seed": lab.args.seed,
               "test_only_addition": "zion-boottest.service", "passed": not failed, "failed_checks": failed, "not_judged": open_, "gaps": gaps,
               "boots": [{**b, "checks": [c.as_dict() for c in b["checks"]]} for b in self.boots], **extra}
        (lab.work / "report.json").write_text(json.dumps(doc, indent=2) + "\n")
        suites = ET.Element("testsuites", name=f"test-boot {lab.args.board}")
        for b in self.boots:
            s = ET.SubElement(suites, "testsuite", name=b["title"], time=str(b["seconds"]), tests=str(len(b["checks"])),
                              failures=str(sum(c.result == "fail" for c in b["checks"])),
                              skipped=str(sum(c.result == "not judged" for c in b["checks"])))
            for c in b["checks"]:
                case = ET.SubElement(s, "testcase", classname=b["name"], name=c.name)
                if c.result != "ok":
                    reason = re.sub(r"[^\t\n\x20-\ud7ff\ue000-\ufffd]", "?", c.reason)
                    if c.result == "fail":
                        ET.SubElement(case, "failure", message=f"{c.gap} {reason}".strip())
                    else:
                        ET.SubElement(case, "skipped", message=reason)
        ET.ElementTree(suites).write(lab.work / "report.xml", encoding="utf-8", xml_declaration=True)
        say(f"\nreport     {lab.work}/report.json, report.xml; raw data of each boot in boot-<name>/report-<n>/")
        say(f"RESULT     {'PASS' if not failed else f'FAIL: {failed} checks failed, gaps: ' + (' '.join(gaps) or 'none known')}")
        if open_:
            say(f"           {len(open_)} NOT JUDGED, a real board must show it: {', '.join(open_)}")
        return failed


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--board", default="kv260")
    p.add_argument("--image", default="zion-image-production")
    p.add_argument("--image-dir", help="directory with the built image (default: this checkout's build)")
    p.add_argument("--build-dir", help="build tree with the Xilinx QEMU (used when IMAGE_DIR is not inside one)")
    p.add_argument("--layer", default=os.environ.get("ZION_LAYER"), help="meta-zion checkout the image was built from (for --slot-switch)")
    p.add_argument("--work", help="scratch and report directory (default: test-boot/<board>)")
    p.add_argument("--reboot", type=int, default=0, metavar="N", help="power cycle N times; identity, account and settings must survive")
    p.add_argument("--slot-switch", action="store_true", help="then boot slot b as after an update, with the same checks")
    p.add_argument("--power-cut", type=int, default=0, metavar="N", help="N times: kill a first boot at a random point, then boot and check")
    p.add_argument("--cut-window", type=float, default=45, help="latest cut, in seconds after the kernel starts")
    p.add_argument("--cut-at", type=float, help="cut at exactly this many seconds")
    p.add_argument("--seed", type=int, default=random.SystemRandom().randrange(1 << 32), help="for the cut points")
    p.add_argument("--boot-budget", type=float, default=90, help="seconds, as measured by systemd in the emulator")
    p.add_argument("--max-wait", type=int, default=120, help="seconds of uptime to wait for the boot to finish")
    p.add_argument("--settle", type=int, default=20, help="seconds to watch the services after that")
    p.add_argument("--timeout", type=int, default=420, help="seconds for one boot including its report")
    p.add_argument("--card-gib", type=int, default=32, help="size of the emulated SD card")
    p.add_argument("--debug-mask", action="append", default=[], metavar="UNIT",
                   help="mask a unit in the scratch copy to look past a known fault; the run then always fails")
    p.add_argument("--kas-image", default="zion-kas:latest")
    p.add_argument("--name-prefix", default="zion-", help="for container names")
    args = p.parse_args()
    if not args.image_dir:
        args.image_dir = ROOT / "build/tmp/deploy/images" / machine_of(args.board)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    lab = None
    try:
        lab = Lab(args)
        lab.prepare()
        run = Run(lab)
        run.everything()
        return 1 if run.write() else 0
    finally:
        if lab:
            lab.kill()
            for f in ("master.img", "disk.img", "plan", "debugfs.cmd", "pre-install.sh", "post-install.sh"):
                (lab.work / f).unlink(missing_ok=True)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except TestError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        sys.exit(2)
