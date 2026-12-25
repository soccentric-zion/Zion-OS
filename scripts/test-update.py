#!/usr/bin/env python3
"""Update the built image in QEMU, with the real web interface, update agent and
swupdate, from an older image to a newer one.

The packages are made by scripts/pack-swu.sh and sent as the update page of the
device does it. Cases, in this order, all starting on the old image in slot a:

  refused    another signing key, another board, an older version: not installed
  power-cut  power fails while slot b is written: the old system starts again
  broken     a required service of the new image fails: the device goes back by itself
  corrupt    one wrong byte in the package, and a package that breaks while slot b is
             written: the install fails and nothing changes, although slot b held a
             complete system before (from the case before)
  update     trial start, health PASS, confirmed by itself, everything kept

The images are never written to. Scratch copies get test-only changes, which are
printed and listed in the report. A restart of the device is a restart of the
emulator on the same disk.

Exit status: 0 passed (checks may be NOT JUDGED, the summary names them), 1 the update
has a fault, 2 the test could not run.
"""
import argparse
import hashlib
import importlib.util
import json
import os
import random
import re
import secrets
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
_spec = importlib.util.spec_from_file_location("test_boot", HERE / "test-boot.py")
test_boot = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(test_boot)
say, judge, TestError = test_boot.say, test_boot.judge, test_boot.TestError

CASES = ("refused", "power-cut", "broken", "corrupt", "update")
OLDER = "0.0.1"          # for the downgrade package, below every release
STAND_IN = "0.5.0"       # for an old image that is a development build (0.0.0)
PUBLIC_KEY = "recipes-swupdate/zion-swupdate-config/files/swupdate-public.pem"
# "?" is no answer: the status could not be read just then.
BUSY = ("?", *judge.STEPS)
BROKEN_UNIT = "instr-monitord.service"
HQ_LINK = "/system/istate/hq-link.yaml"
# Changed by the operator although the image has a default for it, in the logmanager document.
OWN_BUDGET = 48 << 20
ANSWER_S = 5             # the page must not wait longer for the status while an install runs
# What guest.sh writes every 2 s: uptime, number of CPUs, the counters of the "cpu" line in /proc/stat
CPU_LINE = re.compile(rb"ZION-CPU ([\d.]+) (\d+)((?: \d+){8}) end[\r\n]")
# Files in /pst that an update must not touch.
KEPT = re.compile(r"^(machine-id|ssh/.*|system/istate/hq-link\.yaml|webconfig/(cert|key)\.pem)$")


class Stop(Exception):
    """A step failed that the rest of the case needs."""


class Lab(test_boot.Lab):
    def __init__(self, args):
        super().__init__(args)
        self.changes = []
        self.dead_starts = []       # starts in which the emulator itself did nothing

    def plan(self, actions):
        super().plan(actions)
        with open(self.work / "plan", "a") as f:
            f.write(f"OPERATOR_WAIT=7200\nCPU_LINES=1\nTRACE={dict(off=0, full=1, light=2)[self.args.trace]}\n")

    def put(self, img, part, path, text, mode=0o644):
        """Write a root-owned file into a scratch image."""
        tmp = self.work / "put.tmp"
        tmp.write_text(text)
        out = self.debugfs(img, part, [f"rm {path}", f"write /w/put.tmp {path}", f"set_inode_field {path} mode 0{0o100000 | mode:o}",
                                       f"set_inode_field {path} uid 0", f"set_inode_field {path} gid 0", f"stat {path}"], write=True)
        tmp.unlink()
        if "Type: regular" not in out:
            raise TestError(f"could not write {path} in {img}: {out[-300:]}")

    def version(self, img, part):
        m = re.search(r'(?m)^VERSION_ID="?([^"\n]*)', self.debugfs(img, part, ["cat /usr/lib/os-release"]))
        return m[1] if m else ""

    def set_version(self, img, part, version):
        text = self.debugfs(img, part, ["cat /usr/lib/os-release"])
        text = "\n".join(l for l in text.splitlines() if re.match(r"[A-Z_]+=", l)) + "\n"
        new, n = re.subn(r'(?m)^(VERSION|VERSION_ID)=.*$', rf'\1="{version}"', text)
        if n != 2:
            raise TestError(f"no version in /usr/lib/os-release of {img}")
        self.put(img, part, "/usr/lib/os-release", new)

    def dropins(self, img, part):
        """--debug-dropin: the same change in the running copy and in the packages."""
        for item in self.args.debug_dropin:
            unit, _, line = item.partition(":")
            if not re.fullmatch(r"[\w@.-]+\.service", unit) or not re.fullmatch(r"\w+=[^\n]*", line):
                raise TestError(f"--debug-dropin wants UNIT.service:Option=value, not '{item}'")
            self.debugfs(img, part, [f"mkdir /etc/systemd/system/{unit}.d"], write=True)
            self.put(img, part, f"/etc/systemd/system/{unit}.d/zion-debug.conf", f"[Service]\n{line}\n")

    def changed(self, what):
        self.changes.append(what)
        say(f"TEST ONLY  {what}")


class Packages:
    """Makes the .swu files from the new image."""

    def __init__(self, lab, new_dir):
        self.lab = lab
        base = new_dir / f"{lab.prefix}.ext4"
        self.files = {"rootfs": base, "Image": new_dir / "Image", "dtb": new_dir / "system.dtb"}
        for f in self.files.values():
            if not f.is_file():
                raise TestError(f"the new image has no {f}")
        self.keys = {}
        self.new_key("good")
        rootfs = lab.work / "new.ext4"
        test_boot.copy_sparse(base.resolve(), rootfs)
        real = lab.version(rootfs.name, None)
        self.version = lab.args.new_version or real
        if self.version != real:
            lab.changed(f"the version in os-release of the packages: {self.version} instead of {real or 'none'} (--new-version)")
        rootfs.unlink()
        self.old_version = lab.version("master.img", 2)
        number = lambda v: [int(n) for n in v.split(".")] if re.fullmatch(r"\d+(\.\d+)*", v) else []
        if self.old_version == "0.0.0":
            lab.set_version("master.img", 2, STAND_IN)
            lab.changed(f"the version in os-release of the running copy: {STAND_IN}, because the old image is a development build (0.0.0)")
            self.old_version = STAND_IN
        if not number(OLDER) < number(self.old_version) < number(self.version):
            raise TestError(f"cannot update from version '{self.old_version}' to '{self.version}': "
                            f"build the images with ZION_VERSION=x.y.z, the new one higher, both above {OLDER}")

    def new_key(self, name):
        """A throw-away key pair and a copy of the layer's swupdate files that holds the public half."""
        layer = self.lab.work / f"layer-{name}"
        (layer / PUBLIC_KEY).parent.mkdir(parents=True)
        shutil.copytree(self.lab.layer / "swupdate", layer / "swupdate", ignore=shutil.ignore_patterns("keys"))
        key = self.lab.work / f"key-{name}.pem"
        for cmd in (["genrsa", "-out", key, "2048"], ["pkey", "-in", key, "-pubout", "-out", layer / PUBLIC_KEY]):
            subprocess.run(["openssl", *map(str, cmd)], check=True, capture_output=True)
        key.chmod(0o600)
        self.keys[name] = (key, layer)
        return (layer / PUBLIC_KEY).read_text()

    def make(self, name, version=None, key="good", edit=None):
        lab, rootfs = self.lab, self.lab.work / "new.ext4"
        rootfs.unlink(missing_ok=True)
        test_boot.copy_sparse(self.files["rootfs"].resolve(), rootfs)
        lab.inject(rootfs, None)
        lab.dropins(rootfs.name, None)
        version = version or self.version
        if version != lab.version(rootfs.name, None):
            lab.set_version(rootfs.name, None, version)
        if edit:
            edit(rootfs.name)
        lab.tool("e2fsck", "-fy", f"/w/{rootfs.name}", ok=(0, 1))      # as clean as the build leaves it
        out, (keyfile, layer) = lab.work / f"{name}.swu", self.keys[key]
        r = subprocess.run(["nice", "bash", str(HERE / "pack-swu.sh"), str(rootfs), str(self.files["Image"]), str(self.files["dtb"]),
                            str(layer), version, str(lab.work / "swu"), str(out)],
                           env={**os.environ, "SWU_KEY": str(keyfile), "ZION_RELEASE": "1"}, capture_output=True, text=True)
        rootfs.unlink()
        shutil.rmtree(lab.work / "swu", ignore_errors=True)
        if r.returncode:
            raise TestError(f"pack-swu.sh failed: {(r.stderr or r.stdout).strip()[-300:]}")
        say(f"package    {name}: version {version}, {out.stat().st_size >> 20} MiB")
        return out


def damage(package, out):
    """The same package with one wrong byte in the middle of the root filesystem."""
    shutil.copyfile(package, out)
    with open(out, "r+b") as f:
        at = out.stat().st_size // 2
        f.seek(at)
        byte = f.read(1)[0]
        f.seek(at)
        f.write(bytes([byte ^ 0x01]))
    return out


def unpackable(lab, package, key, out):
    """The same package, correctly signed, but the compressed root filesystem is
    broken half way: swupdate finds out while it writes the slot."""
    d = lab.work / "swu"
    d.mkdir()
    run = lambda *cmd, **kw: subprocess.run(cmd, cwd=d, check=True, capture_output=True, **kw).stdout
    try:
        with open(package, "rb") as f:
            names = run("cpio", "-it", "--quiet", stdin=f)
        with open(package, "rb") as f:
            run("cpio", "-id", "--quiet", stdin=f)
        gz = d / "rootfs.ext4.gz"
        before = hashlib.sha256(gz.read_bytes()).hexdigest()
        with open(gz, "r+b") as f:
            f.seek(gz.stat().st_size // 2)
            f.write(bytes(4096))
        text = (d / "sw-description").read_text()
        if text.count(before) != 1:
            raise TestError("the hash of the root filesystem is not in sw-description")
        (d / "sw-description").write_text(text.replace(before, hashlib.sha256(gz.read_bytes()).hexdigest()))
        run("openssl", "dgst", "-sha256", "-sign", str(key), "-out", "sw-description.sig", "sw-description")
        out.write_bytes(run("cpio", "-o", "-H", "newc", "--quiet", input=names))
    finally:
        shutil.rmtree(d)
    return out


class Device:
    """One start of the emulated device, and the operator at its web page."""

    def __init__(self, lab, label):
        self.lab, self.label, self.web = lab, label, None
        self.log = lab.work / f"boot-{label}.console.log"
        self.polls, self.slow = [], []      # answers to status(): (asked, took, answered, phase, percent), notes
        self.connects = 0
        self.power_on()
        # The first line comes from the PMU firmware, which the emulator loads from the
        # build tree: without it nothing of the card has run, so the card is not at fault.
        if not self.first_byte(120):
            self.examine(lab.work / f"boot-{label}.dead-start.txt")
            lab.dead_starts.append(f"{label}: no byte on the console within 120 s, so the emulator was started again; "
                                   f"its state is in boot-{label}.dead-start.txt")
            say(f"  EMULATOR {lab.dead_starts[-1]}")
            self.power_off()
            self.power_on()

    def examine(self, path):
        """The state of both emulators (PMU and APU), twice, to see which threads still
        use the CPU. Their own messages would be on the console, which is empty."""
        look = ("date; ps -eLo pid,tid,stat,wchan:24,time,args --cols 150; ls -ls /tmp/tmp*; "
                "for p in $(pgrep -f qemu-system-); do echo \"== $p\"; cat /proc/$p/status; ls -l /proc/$p/fd; done; cat /proc/net/unix")
        with open(path, "w") as f:
            for _ in range(2):
                subprocess.run(["docker", "exec", self.lab.name, "bash", "-c", look], stdout=f, stderr=subprocess.STDOUT, timeout=60)
                f.flush()
                time.sleep(5)

    def first_byte(self, seconds):
        end = time.monotonic() + seconds
        while not self.console and self.proc.poll() is None and time.monotonic() < end:
            time.sleep(0.5)
        return bool(self.console) or self.proc.poll() is not None

    def power_on(self):
        lab = self.lab
        self.console, self.t0, self.kernel_t0 = b"", time.monotonic(), None     # kernel_t0: uptime 0 of the device
        self.cpu, self.cpu_end = [], 0      # (arrived, judge.Cpu)
        self.proc = subprocess.Popen(lab.docker("python3", *lab.qemu_args(), name=lab.name, stdin=True),
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()

    def _read(self):
        with open(self.log, "wb", 0) as log:
            while data := os.read(self.proc.stdout.fileno(), 65536):
                log.write(data)
                self.console += data
                if not self.kernel_t0 and b"Booting Linux on physical" in self.console:
                    self.kernel_t0 = time.monotonic()
                for m in CPU_LINE.finditer(self.console, self.cpu_end):
                    self.cpu_end = m.end()
                    self.cpu.append((time.monotonic(), judge.Cpu(float(m[1]), int(m[2]), sum(map(int, m[3].split())))))

    def uptime(self, t):
        """Host time -> uptime of the device. A line can only arrive late, so the quickest one is right."""
        return t - (min(arrived - c.uptime for arrived, c in self.cpu) if self.cpu else self.kernel_t0 or self.t0)

    def answers(self, name):
        """Judge the answers to status() since self.polls was emptied."""
        polls = [judge.Poll(self.uptime(p[0]), *p[1:]) for p in self.polls]
        late = [p.asked + p.took for p in polls if p.took > ANSWER_S or not p.answered]
        end = time.monotonic() + 30     # for the snapshot after the last slow answer
        while late and time.monotonic() < end and not (self.cpu and self.cpu[-1][1].uptime >= late[-1]):
            time.sleep(0.5)
        return (judge.status_answers(f"{name}.status_answers", polls, [c for _, c in self.cpu], ANSWER_S),
                judge.status_kept(f"{name}.status_kept", polls))

    def wait_console(self, pattern, seconds, what):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            if m := pattern.search(self.console):
                return m
            if dead := test_boot.DEAD.search(self.console):
                raise Stop(f"{what}: {dead[0].decode(errors='replace')}")
            if self.proc.poll() is not None:
                raise Stop(f"{what}: the emulator ended: {test_boot.last_line(self.console)}")
            time.sleep(0.3)
        raise Stop(f"{what}: not within {seconds} s; last console line: {test_boot.last_line(self.console)}")

    def ready(self):
        self.wait_console(test_boot.READY, self.lab.args.timeout, "the device did not finish its start")
        self.web = subprocess.Popen(["docker", "exec", "-i", self.lab.name, "python3", "/inject/session.py"],
                                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)

    def ask(self, req):
        try:
            self.web.stdin.write(json.dumps(req) + "\n")
            self.web.stdin.flush()
            line = self.web.stdout.readline()
        except OSError as e:
            raise Stop(f"the web session broke: {e}")
        if not line:
            raise Stop("the web session ended")
        return json.loads(line)

    def call(self, method, path, data=None):
        r = self.ask({"method": method, "path": path, "data": data})
        self.connects = r.get("connects", 0)
        return (0, {"error": r["exception"]}) if "exception" in r else (r["status"], r["body"])

    def action(self, action, package_id=""):
        return self.call("POST", "/updates/action", {"action": action, "package_id": package_id})

    def status(self):
        t0, connects = time.monotonic(), self.connects
        code, s = self.call("GET", "/updates/status")
        took = time.monotonic() - t0
        answered = code == 200 and bool(s.get("available"))
        self.polls.append((t0, took, answered, s.get("phase"), s.get("percent", 0)))
        if took > 2:
            line = f"{t0 - (self.kernel_t0 or self.t0):.1f} s after the kernel start: status took {took:.1f} s ({s.get('phase') or s.get('error')})"
            if self.connects > connects:
                line += ", with a new connection"
            for path in ("/auth/whoami", "/settings", "/updates/status") if self.lab.args.trace == "full" else ():
                t1 = time.monotonic()
                c, _ = self.call("GET", path)
                line += f"; then {path} {c} in {time.monotonic() - t1:.1f} s"
            self.slow.append(line)
        if not answered:
            return {"phase": "?", "percent": 0, "detail": f"{code} {s.get('error')}", "slots": {}}
        return {**s, "slots": {x["name"].lower()[-1:]: x for x in s["slots"]}}

    def wait_status(self, test, seconds, every=1.0):
        """(reached, last status)"""
        end = time.monotonic() + seconds
        while True:
            s = self.status()
            if test(s) or time.monotonic() > end:
                return test(s), s
            time.sleep(every)

    def wait_restart(self, seconds, what):
        self.wait_console(re.compile(rb"reboot: Restarting system"), seconds, what)
        time.sleep(1)
        self.power_off()

    def shut_down(self):
        """Let the probe finish its report and switch off."""
        subprocess.run(["docker", "exec", "-d", self.lab.name, "python3", "/inject/client.py", "--done", self.lab.token], capture_output=True)
        m = self.wait_console(test_boot.MARKER, 300, "no report")
        self.wait_console(re.compile(rb"reboot: (Power down|System halted)"), 120, "the device did not switch off")
        self.power_off()
        return {"label": self.label, "report": int(m[1]), "root": m[2].decode(), "error": None, "probes": None}

    def power_off(self):
        """Also a power cut, when the device is running."""
        self.lab.kill()
        self.proc.wait()
        self.reader.join(10)
        if self.web:
            self.web.kill()
            self.web = None


def words(slots):
    return "; ".join(f"{n}: {s['os_version'] or 'no version'} {s['health']}{' running' if s['running'] else ''}"
                     f"{' next' if s['next_boot'] else ''}" for n, s in sorted(slots.items())) or "no slots"


class Test:
    def __init__(self, lab, packages):
        self.lab, self.packages = lab, packages
        self.old = packages.old_version
        self.run = test_boot.Run(lab)
        self.account = {"username": "operator", "password": secrets.token_hex(12)}
        self.link = {"device_id": "boottest-" + secrets.token_hex(4), "endpoint": "192.0.2.1:50051"}
        self.device = self.first = self.kept = None

    # -- recording --------------------------------------------------------------------
    def section(self, name, title):
        self.checks = []
        self.t0 = time.monotonic()
        self.entry = {"name": name, "title": title, "seconds": 0, "console": "", "notes": [], "checks": self.checks}
        self.run.boots.append(self.entry)
        say(f"\n== {title}")

    def check(self, name, ok, reason="", essential=False):
        self.add(judge.Check(name, bool(ok), "" if ok else str(reason)[:600], "G15"))
        if essential and not ok:
            raise Stop(f"{name}: {reason}")
        return ok

    def add(self, c):
        self.checks.append(c)
        self.entry["seconds"] = round(time.monotonic() - self.t0, 1)
        say(f"  {dict(ok='ok  ', fail='FAIL').get(c.result, 'OPEN')} {c.name}{': ' if c.reason else ''}{c.reason}"[:500])

    def note(self, text):
        self.entry["notes"].append(text)
        say(f"  note {text}")

    # -- steps -------------------------------------------------------------------------
    def start(self, label, slot, version, confirmed=True):
        """Start the device and check that the expected system runs with everything it had."""
        self.device = d = Device(self.lab, label)
        self.entry["console"] = str(d.log)
        d.ready()
        code, r = d.call("POST", "/auth/login", self.account)
        self.check(f"{label}.account", code == 200, f"login with the first administrator answered {code} {r}", essential=True)
        self.running(label, slot, version, confirmed)
        code, r = d.call("GET", "/settings")
        self.check(f"{label}.setting", code == 200 and r["settings"].get("hostname") == self.lab.hostname, f"{code} {str(r)[:200]}")
        self.changed_default(label)
        code, r = d.call("GET", "/hq/link")
        self.check(f"{label}.pairing", code == 200 and all(r.get(k) == v for k, v in self.link.items()), f"{code} {r}")

    def changed_default(self, label):
        code, r = self.device.call("GET", "/logs/config")
        self.check(f"{label}.changed_default", code == 200 and r.get("budget_bytes") == OWN_BUDGET,
                   f"the operator set budget_bytes to {OWN_BUDGET}: {code} {str(r)[:200]}")

    def running(self, label, slot, version, confirmed=True):
        other = "b" if slot == "a" else "a"
        ok, s = self.device.wait_status(lambda s: slot in s["slots"], 60)
        me, him = s["slots"].get(slot, {}), s["slots"].get(other, {})
        self.check(f"{label}.slot", me.get("running") and me.get("next_boot") and not him.get("next_boot"),
                   f"slot {slot} should run and start next: {words(s['slots'])} {s['detail']}")
        self.check(f"{label}.version", me.get("os_version") == version, f"slot {slot} should be {version}: {words(s['slots'])}")
        if confirmed:
            self.check(f"{label}.confirmed", me.get("health") == "confirmed", words(s["slots"]))
        self.note(words(s["slots"]))

    def upload(self, name, package):
        r = self.device.ask({"upload": f"/w/{package.name}"})
        if r.get("state") == "done":
            self.note(f"{name}: {package.stat().st_size >> 20} MiB sent in {r['sent_seconds']} s, checked after {r['seconds']} s")
        return r

    def install(self, name, package):
        """Upload and start an install that must be accepted."""
        r = self.upload(name, package)
        self.check(f"{name}.accepted", r.get("state") == "done" and r.get("signature_valid") and r.get("compatible"), r, essential=True)
        code, a = self.device.action("install", r["package_id"])
        self.check(f"{name}.install_starts", code == 200, f"{code} {a}", essential=True)
        return r

    def written(self, name):
        seen, t0 = [], time.monotonic()
        self.device.polls, self.device.slow = [], []
        def done(s):
            phase = s["phase"] if s["phase"] != "?" else f"(no answer: {s['detail'][:120]})"
            if phase not in seen:
                seen.append(phase)
            return s["phase"] in ("awaiting-reboot", "failed", "cancelled")
        start = t0 - (self.device.kernel_t0 or self.device.t0)
        ok, s = self.device.wait_status(done, self.lab.args.install_timeout, every=self.lab.args.poll)
        self.note(f"{name}: install from {start:.1f} to {start + time.monotonic() - t0:.1f} s after the kernel start")
        self.note(f"{name}: {' > '.join(seen)} in {time.monotonic() - t0:.0f} s")
        d = self.device
        for line in d.slow:
            self.note(line)
        for c in d.answers(name):
            self.add(c)
        self.note(f"{name}: slowest status answer {max(p[1] for p in d.polls):.1f} s")
        return s

    def restart(self, name):
        code, r = self.device.action("reboot")
        # The answer may be lost when the device goes down at once.
        self.check(f"{name}.reboot", code in (0, 200), f"{code} {r}")
        self.device.wait_restart(180, "the device did not restart")
        if self.lab.args.trace != "off":
            out = self.lab.debugfs("disk.img", 2, ["ls -p /zion-boottest"])
            n = max([int(m) for m in re.findall(r"/report-(\d+)/", out)], default=0)
            (self.lab.work / f"trace-{name}.txt").write_text(self.lab.debugfs("disk.img", 2, [f"cat /zion-boottest/report-{n}/trace"]))
            self.note(f"trace: {self.lab.work}/trace-{name}.txt")

    def untouched(self, name):
        ok, s = self.device.wait_status(lambda s: s["phase"] not in BUSY, 60)
        a, b = s["slots"].get("a", {}), s["slots"].get("b", {})
        self.check(f"{name}.nothing_changes", a.get("running") and a.get("next_boot") and a.get("health") == "confirmed" and not b.get("next_boot"),
                   words(s["slots"]))

    def identity(self):
        """{path: sha256} of the files in /pst that must stay, read from the switched-off disk."""
        out = self.lab.work / "pst"
        shutil.rmtree(out, ignore_errors=True)
        out.mkdir()
        img = self.lab.work / "part.img"
        start, size = self.lab.parts[4]
        test_boot.copy_sparse(self.lab.disk, img, start, size=size)
        self.lab.tool("e2fsck", "-fy", f"/w/{img.name}", ok=(0, 1))
        self.lab.debugfs(img.name, None, ["rdump / /w/pst"])
        img.unlink()
        files = {str(f.relative_to(out)): hashlib.sha256(f.read_bytes()).hexdigest() for f in out.rglob("*") if f.is_file()}
        shutil.rmtree(out)
        return {k: v for k, v in files.items() if KEPT.match(k)}

    # -- the cases ---------------------------------------------------------------------
    def setup(self):
        self.section("old", f"old image {self.old} in slot a: administrator, setting, pairing")
        self.device = d = Device(self.lab, "old")
        self.entry["console"] = str(d.log)
        d.ready()
        codes = test_boot.SETUP_CODE.findall(d.console)
        code, r = d.call("POST", "/auth/first-boot", {**self.account, "setup_code": codes[-1].decode() if codes else ""})
        self.check("old.claim", code == 200, f"{code} {r}", essential=True)
        for _ in range(5):      # a refusal by the device service is a fault, but not of the update
            code, r = d.call("PUT", "/settings", {"hostname": self.lab.hostname})
            if code == 200:
                break
            time.sleep(2)
        self.check("old.setting", code == 200, f"{code} {r}", essential=True)
        code, r = d.call("PUT", "/logs/config", {"budget_bytes": OWN_BUDGET})
        self.check("old.change_default", code in (200, 202), f"{code} {r}", essential=True)
        self.changed_default("old")
        self.running("old", "a", self.old)
        self.first, _ = self.lab.collect(d.shut_down(), 2)
        self.lab.put("disk.img", 4, HQ_LINK, json.dumps({**self.link, "ca_pem": "", "credential": secrets.token_hex(16),
                                                         "config_signing_public_key": "", "config_revision": "0", "last_online_unix_ms": 0}) + "\n", 0o600)
        ids = dict(l.split(":")[0:3:2] for l in self.lab.debugfs("disk.img", 2, ["cat /etc/passwd"]).splitlines() if l.count(":") == 6)
        self.lab.debugfs("disk.img", 4, [f"set_inode_field {HQ_LINK} uid {ids['instr-istate']}"], write=True)
        self.lab.changed("a made-up HQ pairing (unreachable address) in /pst of the scratch disk, to see that it is kept")
        self.kept = self.identity()
        need = {"machine-id", HQ_LINK[1:]}
        self.check("old.identity", need <= set(self.kept) and any(k.startswith("ssh/") for k in self.kept), f"in /pst: {sorted(self.kept)}", essential=True)

    def on_old(self, label):
        if not self.device or not self.device.web:
            self.start(label, "a", self.old)

    def case_refused(self):
        self.section("refused", "packages that must be refused")
        kr = lambda img: self.lab.put(img, None, "/etc/hwrevision", "zion kr260-1.0\n" if self.lab.args.board == "kv260" else "zion kv260-1.0\n")
        self.packages.new_key("other")
        cases = (("other-key", dict(key="other"), "signature_valid"), ("other-board", dict(edit=kr), "compatible"),
                 ("downgrade", dict(version=OLDER), None))
        made = [(name, self.packages.make(name, **how), flag) for name, how, flag in cases]
        self.on_old("refused")
        for name, package, flag in made:
            r = self.upload(name, package)
            package.unlink()
            if r.get("state") != "done":
                self.check(f"{name}.refused", True)
                self.note(f"{name}: refused at the upload: {r.get('error')}")
            else:
                if flag:
                    self.check(f"{name}.reported", r[flag] is False, f"the device calls it {flag}: {r}")
                else:
                    self.check(f"{name}.reported", any("downgrade" in w for w in r["warnings"]), f"no warning: {r}")
                code, a = self.device.action("install", r["package_id"])
                if code == 200:         # accepted: see what becomes of it
                    s = self.written(name)
                    self.check(f"{name}.refused", s["phase"] == "failed", f"the install was accepted and ended as {s['phase']}")
                else:
                    self.check(f"{name}.refused", 400 <= code, f"{code} {a}")
                    self.note(f"{name}: {code} {a.get('error')}")
                self.device.action("discard", r["package_id"])
            self.untouched(name)

    def case_corrupt(self, good):
        self.section("corrupt", "damaged packages")
        bad = {"corrupt": damage(good, self.lab.work / "corrupt.swu"),
               "half-written": unpackable(self.lab, good, self.packages.keys["good"][0], self.lab.work / "half-written.swu")}
        self.on_old("corrupt")
        for name, package in bad.items():
            r = self.upload(name, package)
            package.unlink()
            if r.get("state") != "done":
                self.check(f"{name}.fails", name == "corrupt", f"a signed package was refused at the upload: {r}")
                self.note(f"{name}: refused at the upload: {r.get('error')}")
            else:
                code, a = self.device.action("install", r["package_id"])
                self.check(f"{name}.install_starts", code == 200, f"{code} {a}", essential=True)
                s = self.written(name)
                self.check(f"{name}.fails", s["phase"] == "failed", f"the install ended as {s['phase']}")
                # A person must learn something from it: words, not the {"0": {"VERSION"... of swupdate.
                self.check(f"{name}.says_why", re.search(r"[A-Za-z]{3,} [A-Za-z]{2,}", s["detail"]) and "{" not in s["detail"],
                           f"the reason shown is '{s['detail']}'")
                self.note(f"{name}: reason shown: {s['detail']}")
                self.device.action("discard", r["package_id"])
            self.untouched(name)

    def case_power_cut(self, good):
        self.section("power-cut", "power cut while slot b is written")
        self.on_old("before-cut")
        self.install("power-cut", good)
        at = self.lab.args.cut_percent if self.lab.args.cut_percent is not None else random.Random(self.lab.args.seed).randrange(5, 60)
        ok, s = self.device.wait_status(lambda s: s["phase"] not in BUSY or (s["phase"] == "writing-rootfs" and s["percent"] >= at)
                                        or s["phase"] in ("writing-boot", "finalizing"), self.lab.args.install_timeout, every=0.3)
        self.device.power_off()
        self.check("power-cut.during_install", s["phase"] in BUSY[1:], f"the cut came too late: {s['phase']}", essential=True)
        self.note(f"cut during {s['phase']} at {s['percent']} % (wanted {at} %)")
        self.start("after-cut", "a", self.old)
        self.healthy("after-cut")

    def healthy(self, name):
        """Health as the console and the web page show it is judged by the probe later; here: no failed unit on the console."""
        failed = re.findall(rb"\[\x1b\[[0-9;]*mFAILED\x1b\[0m\] ([^\r\n]*)", self.device.console)
        self.check(f"{name}.no_failed_units", not failed, b"; ".join(failed).decode(errors="replace"))

    def case_broken(self):
        self.section("broken", f"new image whose {BROKEN_UNIT} does not start")
        folder = f"/etc/systemd/system/{BROKEN_UNIT}.d"
        def edit(img):
            self.lab.debugfs(img, None, [f"mkdir {folder}"], write=True)
            self.lab.put(img, None, f"{folder}/zion-boottest.conf", "[Service]\nExecStart=\nExecStart=/bin/false\n")
        package = self.packages.make("broken", edit=edit)
        self.on_old("before-broken")
        self.install("broken", package)
        s = self.written("broken")
        package.unlink()
        self.check("broken.installed", s["phase"] == "awaiting-reboot", f"{s['phase']}: {s['detail']}", essential=True)
        self.restart("broken")
        t0 = time.monotonic()
        self.device = Device(self.lab, "broken")
        self.device.wait_restart(self.lab.args.rollback_timeout, "the device did not go back by itself")
        self.check("broken.leaves_by_itself", True)
        self.note(f"restarted by itself {time.monotonic() - t0:.0f} s after power-on")
        self.check("broken.was_running", re.search(rb"Kernel command line:[^\r\n]* root=\S*3 ", self.device.console), "the kernel did not start with slot b")
        self.start("rolled-back", "a", self.old)
        self.healthy("rolled-back")
        # The new system had its hands on the configuration in /pst: the old one must still accept it.
        report, _ = self.lab.collect(self.device.shut_down(), 2)
        self.add(judge.daemons_configured("rolled-back.daemons_configured", report))

    def case_update(self, good):
        self.section("update", f"update from {self.old} to {self.packages.version}")
        self.on_old("before-update")
        r = self.install("update", good)
        self.check("update.version_shown", r["version"] == self.packages.version, r)
        s = self.written("update")
        self.check("update.installed", s["phase"] == "awaiting-reboot", f"{s['phase']}: {s['detail']}", essential=True)
        b = s["slots"].get("b", {})
        # ota.proto: the version of a slot that cannot be read is empty. A wrong one is a fault.
        self.check("update.armed", b.get("next_boot") and b.get("health") == "pending-boot" and b.get("os_version") in ("", self.packages.version),
                   words(s["slots"]))
        if not b.get("os_version"):
            self.note("the page cannot name the version waiting in slot b ('Version not known')")
        self.restart("update")
        self.start("trial", "b", self.packages.version, confirmed=False)
        s = self.device.status()
        health = s["slots"].get("b", {}).get("health")
        self.check("trial.on_trial", health in ("trial", "confirmed"), words(s["slots"]))
        t0 = time.monotonic()
        ok, s = self.device.wait_status(lambda s: s["slots"].get("b", {}).get("health") == "confirmed", 180)
        self.check("update.confirmed_by_itself", ok, words(s["slots"]))
        if ok:
            self.note(f"was '{health}' when the operator logged in, confirmed {time.monotonic() - t0:.0f} s later" if health != "confirmed"
                      else "already confirmed when the operator logged in")
        self.finish("trial", "the updated system on its first start")
        self.section("next-start", "the updated system on its next start")
        self.start("next-start", "b", self.packages.version)
        self.finish("next-start", "the updated system on its next start")

    def finish(self, label, title):
        """Switch off and judge the device's own report like test-boot does."""
        res = self.device.shut_down()
        report, part = self.lab.collect(res, 3)
        # The operator is not client.py here: what that would have seen.
        report.probes.update({"login.http": "200", "setting_get": json.dumps({"hostname": self.lab.hostname}, separators=(",", ":"))})
        j = judge.Judge(report, image=self.lab.args.image.rsplit("-", 1)[-1], board=self.lab.args.board, budget=self.lab.args.boot_budget, root_part=3)
        web = ("http.", "https.")       # client.py's probes; the session above used https
        checks = [c for c in j.run(["verify"]) if not c.name.startswith(web)] + judge.same_device(self.first, report, self.lab.hostname)
        denied = sorted({f"{judge.unit_of(e)}: {e['MESSAGE'][:160]}" for e in j.log if re.search(r"permission denied|EACCES", e["MESSAGE"], re.I)})
        checks.append(judge.Check(f"{label}.no_permission_denied", not denied, "; ".join(denied[:4]), "G15"))
        lost = [l for l in report.lines("pst_files") if "|UNKNOWN|" in l]
        checks.append(judge.Check(f"{label}.pst_owners_known", report.lines("pst_files") and not lost, "files of nobody in /pst: " + "; ".join(lost[:4]), "G15"))
        checks.append(judge.daemons_configured(f"{label}.daemons_configured", report))
        checks.append(judge.warnings_stored(f"{label}.system_warnings", report))
        now = self.identity()
        wrong = sorted(k for k in self.kept if now.get(k) != self.kept[k])
        checks.append(judge.Check(f"{label}.identity_files", not wrong, "changed or missing in /pst: " + ", ".join(wrong), "G15"))
        checks += self.lab.fsck()
        self.checks += checks
        bad = [c for c in checks if not c.ok]
        say(f"  {len(checks) - len(bad)} checks of the device's own report passed, {len(bad)} failed")
        for c in bad:
            say(f"  FAIL {c.name}: {c.reason}"[:500])
        for n in j.notes:
            self.note(n)

    def evidence(self):
        """After a fault: keep the device's report, and show what the update services logged."""
        d, self.device = self.device, None
        if not d:
            return
        try:
            if not d.web:
                raise Stop("the device was not up")
            report, _ = self.lab.collect(d.shut_down(), 2)
            lines = [e["MESSAGE"] for e in report.journal() if re.match(r"(swupdate|zion-ota-agent|instr-ota)\.", (e.get("_SYSTEMD_UNIT") or ""))]
            for l in lines[-25:]:
                self.note(f"log: {str(l)[:300]}")
        except (Stop, TestError) as e:
            self.note(f"no report from the device: {e}")
            d.power_off()

    def everything(self, cases):
        need = {"corrupt", "power-cut", "update"} & set(cases)
        good = self.packages.make("good") if need else None
        self.setup()
        for case in cases:
            try:
                getattr(self, "case_" + case.replace("-", "_"))(*([good] if case in need else []))
            except Stop as e:
                self.check(f"{case}.finished", False, e)
                self.evidence()


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--board", default="kv260")
    p.add_argument("--image", default="zion-image-production")
    p.add_argument("--old-dir", required=True, dest="image_dir", help="directory with the image that runs first")
    p.add_argument("--new-dir", help="directory with the image to update to (default: this checkout's build)")
    p.add_argument("--new-version", metavar="X.Y.Z", help="give the packages this version, to test with only one image")
    p.add_argument("--build-dir", help="build tree with the Xilinx QEMU (used when --old-dir is not inside one)")
    p.add_argument("--layer", default=os.environ.get("ZION_LAYER"), help="meta-zion checkout of the new image")
    p.add_argument("--work", help="scratch and report directory (default: test-boot/<board>-update)")
    p.add_argument("--cases", default=",".join(CASES), help="comma separated, default: %(default)s")
    p.add_argument("--cut-percent", type=int, help="cut the power at this install percentage")
    p.add_argument("--seed", type=int, default=random.SystemRandom().randrange(1 << 32), help="for the cut point")
    p.add_argument("--timeout", type=int, default=600, help="seconds for one start")
    p.add_argument("--install-timeout", type=int, default=1200)
    p.add_argument("--rollback-timeout", type=int, default=900)
    p.add_argument("--boot-budget", type=float, default=90)
    p.add_argument("--max-wait", type=int, default=180)
    p.add_argument("--settle", type=int, default=5)
    p.add_argument("--card-gib", type=int, default=32)
    p.add_argument("--debug-dropin", action="append", default=[], metavar="UNIT:OPTION=VALUE",
                   help="change a unit in the scratch copies to look past a known fault; the run then always fails")
    p.add_argument("--trace", nargs="?", choices=("off", "light", "full"), const="full", default="off",
                   help="record who uses the CPUs and what the threads of the update chain wait for, disk or CPU (trace-<case>.txt)")
    p.add_argument("--poll", type=float, default=1.0, help="seconds between two questions for the status during an install")
    p.add_argument("--kas-image", default="zion-kas:latest")
    p.add_argument("--name-prefix", default="zion-", help="for container names")
    args = p.parse_args()
    args.slot_switch, args.debug_mask = False, []
    cases = args.cases.split(",")
    if unknown := set(cases) - set(CASES):
        p.error(f"unknown case: {', '.join(sorted(unknown))}")
    args.work = args.work or str(test_boot.ROOT / "test-boot" / f"{args.board}-update")
    new_dir = Path(args.new_dir or test_boot.ROOT / "build/tmp/deploy/images" / test_boot.machine_of(args.board)).resolve()
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    lab = test = None
    try:
        lab = Lab(args)
        for old in [*lab.work.glob("layer-*"), *lab.work.glob("key-*.pem"), *lab.work.glob("*.swu")]:
            shutil.rmtree(old) if old.is_dir() else old.unlink()
        lab.prepare()
        packages = Packages(lab, new_dir)
        lab.dropins("master.img", 2)
        for item in args.debug_dropin:
            lab.changed(f"DEBUG: {item} in the running copy and in the packages; this run can only end in FAIL")
        lab.changed("the test unit zion-boottest.service in the running copy and in the packages")
        lab.changed(f"version {OLDER} in the downgrade package; the update goes from {packages.old_version} to {packages.version}")
        lab.put("master.img", 2, "/etc/swupdate/swupdate-public.pem", (packages.keys["good"][1] / PUBLIC_KEY).read_text())
        lab.changed("a throw-away public key in the running copy (/etc/swupdate/swupdate-public.pem); the packages keep the real one")
        lab.fresh_disk()
        test = Test(lab, packages)
        try:
            test.everything([c for c in CASES if c in cases])
        except Stop as e:
            test.check("setup.finished", False, e)
        if args.debug_dropin:
            test.section("debug", "debug run")
            test.check("debug.unchanged_units", False, "units were changed: " + ", ".join(args.debug_dropin))
        info = {"kind": "update", "new_image": str(packages.files["rootfs"].resolve()), "test_only_changes": lab.changes, "cases": cases,
                "emulator_dead_starts": lab.dead_starts}
        return 1 if test.run.write(**info) else 0
    finally:
        if lab:
            lab.kill()
            for pattern in ("master.img", "disk.img", "part.img", "new.ext4", "plan", "debugfs.cmd", "put.tmp", "*.swu", "key-*.pem"):
                for f in lab.work.glob(pattern):
                    f.unlink()


if __name__ == "__main__":
    try:
        sys.exit(main())
    except TestError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        sys.exit(2)
