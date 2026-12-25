"""Tests for scripts/boottest/judge.py: a healthy device passes every check, and
each known fault is named. Run with `make test-scripts`."""
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts/boottest"))
import judge  # noqa: E402

ID = "0123456789abcdef0123456789abcdef"


HEAD = "  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode\n"


def sock(addr, state, inode):
    return f"   0: {addr} 00000000:0000 {state} 00000000:00000000 00:00000000 00000000     0        0 {inode} 1\n"


NET = {
    "net_tcp": HEAD + sock("00000000:0050", "0A", 1) + sock("00000000:20FB", "0A", 2) + sock("3500007F:0035", "0A", 3)
               + sock("0100007F:9999", "01", 9),       # an established connection is not a listener
    "net_tcp6": HEAD, "net_udp": HEAD + sock("00000000:0044", "07", 5),
    "net_udp6": HEAD + sock("00000000000000000000000001000000:0143", "07", 4),
    "sockets": "1 init.scope\n1 webconfigd.service\n2 webconfigd.service\n2 init.scope\n3 systemd-resolved.service\n4 chronyd.service\n5 systemd-networkd.service\n",
}


def entry(msg, unit="", prio=6, ident="systemd", sec=1):
    return json.dumps({"MESSAGE": msg, "PRIORITY": str(prio), "SYSLOG_IDENTIFIER": ident,
                       "_SYSTEMD_UNIT": unit, "__REALTIME_TIMESTAMP": str(sec * 1000000)})


def units(**changes):
    out = []
    for u in judge.UNITS:
        p = {"Id": u + ".service", "LoadState": "loaded", "ActiveState": "active", "SubState": "running",
             "NRestarts": "0"} | changes.get(u.replace("-", "_"), {})
        out.append("\n".join(f"{k}={v}" for k, v in p.items()))
    return "\n\n".join(out) + "\n"


def healthy():
    disk = 32 << 30
    layout = [("boot", 8192, 512), ("rootfs-a", 1056768, 8192), ("rootfs-b", 17833984, 8192), ("pst", 34611200, 2048)]
    start = 34611200 + 4194304
    blk = [f'NAME="mmcblk1" TYPE="disk" PTTYPE="gpt" PARTN="" PARTLABEL="" LABEL="" FSTYPE="" START="" SIZE="{disk}" MOUNTPOINT=""']
    for i, (name, first, mib) in enumerate(layout, 1):
        blk.append(f'NAME="mmcblk1p{i}" TYPE="part" PTTYPE="gpt" PARTN="{i}" PARTLABEL="{name}" LABEL="{name}" '
                   f'FSTYPE="ext4" START="{first}" SIZE="{mib << 20}" MOUNTPOINT=""')
    home = disk - start * 512 - (1 << 20)
    blk.append(f'NAME="mmcblk1p5" TYPE="part" PTTYPE="gpt" PARTN="5" PARTLABEL="home" LABEL="home" '
               f'FSTYPE="ext4" START="{start}" SIZE="{home}" MOUNTPOINT="/home"')
    perms = [f"{p}|{u}|{g}|{m}|directory" for p, (u, g, m) in judge.PERMS.items()]
    perms.append("/run/instrumentation|instr-istate|instr|1775|directory")
    perms += [f"/run/instrumentation/{n}|{u}|{g or 'instr'}|{m}|socket" for n, (u, g, m) in judge.SOCKETS.items()]
    v = {
        "complete": "ok", "state": "running", "failed": "", "jobs": "", "units_before": units(), "units": units(),
        "units_after": units(), "analyze": "Startup finished in 4s (kernel) + 41.0s (userspace) = 45.6s \n",
        "health_wait": "4 70\n", "health": "PASS: 13 required services active\nage=7\n",
        "spokes": json.dumps({"ok": True, "data": [{"name": s, "live": True} for s in judge.SPOKES]}),
        "mounts": "/ /dev/mmcblk1p2 ext4 rw\n/boot /dev/mmcblk1p1 vfat ro\n/pst /dev/mmcblk1p4 ext4 rw\n/home /dev/mmcblk1p5 ext4 rw\n",
        "lsblk": "\n".join(blk), "df": f"Mounted 1B-blocks Avail\n/ 8 8\n/home {int(home * 0.98)} 1\n",
        "perms": "\n".join(perms), "pst_files": "/pst/system/istate/hq-link.yaml|instr-istate|instr|600|regular file\n"
                                                "/pst/ssh/k.pub|root|root|644|regular file",
        "groups": "instr-istate: instr\ninstr-ota: instr zion-ota\nwebconfig: webconfig instr-config\n",
        "machine_id": f"{ID}\n{ID}\n", "host_keys": "aa  /pst/ssh/k.pub\n",
        **NET,
        "http80": "GET 308 https://127.0.0.1:8443/\nAPI 308 https://127.0.0.1:8443/x\nPOST 308 https://127.0.0.1:8443/y\n",
        "https": "200\n", "nft": "", "wireguard": "", "bond": "", "vlan": "",
        "timesyncd": "LoadState=not-found\n", "chronyd": "active", "chronyc": "Reference ID : 0\n",
        "chrony_conf": "sourcedir /run/zion-net/chrony\n",
        "sshd_conf": "Include /run/zion-net/sshd/*.conf\nAuthorizedKeysCommand /usr/libexec/zion-authorized-keys %u\n",
        "passwords": "root locked\nzion locked\n", "debug_tools": "", "unit_files": "webconfigd.service enabled enabled\nrpcbind.service masked enabled\n",
        "journal": "\n".join(entry(f"line {i}", "x.service", sec=i) for i in range(200)),
        "setup_code": "webconfig|webconfig|600\nA2B3C4D5E6\n", "console_setup_code": "A2B3C4D5E6", "claim_nocode.http": "403", "claim_wrongcode.http": "403",
        "claim.http": "200", "setting_get.http": "200", "setting_put.http": "200", "hostname_wanted": "zion-1",
        "login.http": "200", "setting_get": '{"hostname":"zion-1"}', "hostname": "zion-1\n",
    }
    v.update({k + ".rc": "0" for k in list(v) if "." not in k})
    v["setup_code_after.rc"] = "2"
    return v


def failures(probes, image="production", actions=("admin",), **kw):
    return {c.name: c for c in judge.Judge(judge.Report(probes), image=image, **kw).run(actions) if not c.ok}


class JudgeTest(unittest.TestCase):
    def test_healthy_device_passes(self):
        self.assertEqual({}, failures(healthy()))

    def test_missing_probes_fail(self):
        bad = failures({"complete": "ok"})
        for name in ("system.running", "unit.instr-istate.active", "istate.spokes", "health.pass",
                     "mount./pst", "home.partition_grown", "ports.expected_only", "http.redirects_only", "https.works",
                     "kernel.nft", "access.no_passwords", "image.no_extra_services", "journal.readable", "claim.works"):
            self.assertIn(name, bad)

    def test_unfinished_report_gives_one_reason(self):
        self.assertEqual(["report.complete"], list(failures({})))

    def test_unread_owners_are_not_blamed_on_the_image(self):
        bad = failures(healthy() | {"sockets": "", "sockets.rc": "124"})
        self.assertIn("could not be listed", str(bad["ports.expected_only"]))
        self.assertNotIn("ports.https_listening", bad)

    def test_slow_boot_names_its_cause(self):
        slow = healthy() | {"analyze": "Startup finished in 4s (kernel) + 2min 10.0s (userspace) = 2min 14.0s \n",
                            "blame": "1min 2.5s a.service\n   30.1s dev-x.device\n   20.0s b.service\n 300ms c.service\n"}
        c = failures(slow)["system.boot_time"]
        self.assertIn("134 s", c.reason)
        self.assertIn("a.service 1min 2.5s, b.service 20.0s, c.service 300ms", c.reason)
        self.assertNotIn("UNRELIABLE", c.reason)
        c = failures(slow, overload="host load 40 on 32 CPUs")["system.boot_time"]     # still not a pass
        self.assertIn("UNRELIABLE, host load 40", c.reason)

    def test_ssh_is_never_open(self):
        for change in ({"unit_files": "a.service static -\nsshd.socket enabled disabled\n"},
                       {"journal": self.add_journal(entry("Listening on sshd.socket."))},
                       {"net_tcp6": HEAD + sock("0" * 32 + ":0016", "0A", 7)},
                       {"unit_files.rc": "124"}):
            self.assertIn("ports.no_ssh", failures(healthy() | change))
        self.assertNotIn("ports.no_ssh", failures(healthy() | {"unit_files": "sshd.socket disabled disabled\n"}))
        self.assertNotIn("ports.no_ssh", failures(healthy() | {"unit_files": "sshd.socket enabled disabled\n"}, image="ivv"))

    def test_judging_from_outside(self):
        shadow = "root:{}:19000:0:99999:7:::\ndaemon:*:19000:0:99999:7:::\n"
        parts = {4: (0, 2 << 30), 5: (2 << 30, 30 << 30)}
        good = {"size": 32 << 30, "table": "gpt", "parts": parts, "shadow": shadow.format("*"), "sockets": "/1/040755/0/0/dbus.socket//\n",
                "labels": {1: ["boot"], 2: ["rootfs-a"], 3: ["rootfs-b", ""], 4: ["pst"], 5: ["home"]}}
        boot = "Welcome to Zion OS\n[\x1b[0;32m  OK  \x1b[0m] Reached target \x1b[0;1;39mMulti-User System\x1b[0m.\n"
        bad = lambda *a: {c.name for c in judge.from_outside(*a) if not c.ok}
        self.assertEqual(set(), bad(boot, good))
        self.assertEqual({"disk.gpt", "disk.p4", "disk.p5", "home.partition_grown", "ports.no_ssh", "access.no_passwords",
                          "system.failed_units", "image.product_names"},
                         bad(boot + "[\x1b[0;1;31mFAILED\x1b[0m] Failed to start \x1b[0;1;39mArches istate\x1b[0m.\n",
                             good | {"table": "dos", "labels": good["labels"] | {4: ["home"], 5: []}, "sockets": "sshd.socket",
                                     "shadow": shadow.format("$6$x$y")}))
        self.assertEqual([], judge.from_outside("", {}))        # no data, no verdict
        self.assertNotIn("$6$", str(judge.from_outside(boot, good | {"shadow": shadow.format("$6$x$y")})))

    def test_hardware_missing_in_the_emulator(self):
        line = "ina260-adc 1-0040: Error configuring the device"
        def run(msg, board, ident="kernel"):
            j = judge.Judge(judge.Report(healthy() | {"journal": self.add_journal(entry(msg, prio=3, ident=ident))}), board=board)
            failed = "journal.no_errors" in [c.name for c in j.run() if not c.ok]
            return failed, any("power sensor not in the emulator: check on a board" in n for n in j.notes)
        self.assertEqual((False, True), run(line, "kr260"))
        for other in ((line, "kv260"), (line.replace("0040", "0041"), "kr260"), (line.replace("1-", "2-"), "kr260"),
                      (line + " again", "kr260"), ("ina260-adc 1-0040: probe failed", "kr260"), (line, "kr260", "myapp")):
            self.assertEqual((True, False), run(*other), other)

    def test_time_spans(self):
        for text, want in (("45.6s", 45.6), ("1min 511ms", 60.511), ("2min 14.0s", 134), ("900ms", 0.9), ("", None)):
            self.assertEqual(want, judge.seconds(text))
        self.assertNotIn("system.boot_time", failures(healthy() | {
            "analyze": "Startup finished in 4s (kernel) + 56s (userspace) = 1min 511ms \nmulti-user.target reached after 53s in userspace.\n"}))
        self.assertIn("system.boot_time", failures(healthy() | {"analyze": "Bootup is not yet finished"}))

    def test_setting(self):
        self.assertIn("setting.applied", failures(healthy() | {"hostname": "zion\n"}))
        self.assertIn("setting.confirm", failures(healthy() | {"setting_confirm.http": "409"}))
        self.assertIn("setting.put", failures(healthy() | {"setting_put.http": "405"}))

    def test_notes(self):
        j = judge.Judge(judge.Report(healthy() | {"journal": self.add_journal(
            entry("a.service: ProtectHostname=yes is configured, but the kernel does not support UTS namespaces, ignoring.", "a.service", 4),
            entry("Using degraded feature set UDP instead of UDP+EDNS0 for DNS server 10.0.2.3.", prio=4),
            entry("Using degraded feature set UDP instead of UDP+EDNS0 for DNS server 8.8.8.8.", prio=4))}))
        j.run()
        self.assertEqual(4, len(j.notes), j.notes)
        self.assertIn("boot took 46 s", j.notes[0])
        self.assertIn("health was PASS 4 s after settling, 70 s after power-on", j.notes[1])
        self.assertIn("ProtectHostname=, so these units run without it: a", j.notes[2])
        self.assertIn("8.8.8.8", j.notes[3])

    def fault(self, name, gap=None, image="production", **changes):
        probes = healthy() | {k.replace("__", "."): v for k, v in changes.items()}
        bad = failures(probes, image)
        self.assertIn(name, bad)
        self.assertNotIn("\n", bad[name].reason)
        if gap:
            self.assertEqual(gap, bad[name].gap)
        return bad[name].reason

    def add_journal(self, *lines):
        return healthy()["journal"] + "\n" + "\n".join(lines)

    def test_known_gaps_are_named(self):
        u = units(instr_istate={"ActiveState": "failed", "SubState": "failed"})
        self.fault("pst.usable_by_units", "G01", units=u, journal=self.add_journal(
            entry("instr-istate.service: Failed to set up mount namespacing: /pst: No such file or directory", "instr-istate.service")))
        self.fault("sockets.creatable", "G02", journal=self.add_journal(
            entry("io: bind failed: Permission denied (/run/instrumentation/ota-ctrl.sock)", "instr-ota.service")))
        self.assertIn("1 production units are down", self.fault("health.honest", "G04", units=u))
        lsblk = healthy()["lsblk"].splitlines()
        lsblk[-1] = lsblk[-1].split(' SIZE=')[0] + f' SIZE="{512 << 20}" MOUNTPOINT="/home"'
        self.assertIn("512 MiB", self.fault("home.partition_grown", "G05", lsblk="\n".join(lsblk)))
        self.fault("journal.no_loops", "G06", journal=self.add_journal(
            *[entry("HQ session established", "instr-istate.service", sec=9)] * 32))
        self.fault("kernel.nft", "G09", nft__rc="1", nft="cache initialization failed: Invalid argument")
        self.fault("time.no_timesyncd", "G13", timesyncd="LoadState=loaded\nActiveState=inactive\n")
        self.fault("access.no_passwords", "G29", passwords="root locked\nzion set\n")
        self.fault("claim.refused_nocode", "G30", claim_nocode__http="200")
        self.fault("http.redirects_only", "G31", http80="GET 200 \nAPI 308 https://x:8443/\nPOST 308 https://x:8443/\n")
        self.fault("perm.pst_files", "G32", pst_files="/pst/backup/a.abk|instr-backup|instr|644|regular file")
        self.fault("sockets.owners", "G33", perms=healthy()["perms"].replace("instr-ota|instr-istate|660", "instr-ota|instr|660"))

    def test_restarts_and_late_crashes(self):
        self.assertIn("3 times, 3 of them after", self.fault("unit.webconfigd.restarts", units=units(webconfigd={"NRestarts": "3"})))
        self.fault("unit.webconfigd.stays_up", units_after=units(webconfigd={"NRestarts": "1"}))

    def test_listeners(self):
        ssh = NET["net_tcp6"] + sock("00000000000000000000000000000000:0016", "0A", 6)
        self.assertIn("? on tcp :::22", self.fault("ports.expected_only", "G29", net_tcp6=ssh))
        self.assertNotIn("ports.expected_only", failures(healthy() | {"net_tcp6": ssh}, "ivv"))

    def test_the_sdk_port_is_for_the_validation_image_only(self):
        sdk = NET["net_tcp6"] + "   5: 00000000000000000000000000000000:C384 00000000000000000000000000000000:0000 0A 0 0 0 0 0 9999\n"
        owned = healthy()["sockets"] + "9999 zion-client.service\n"
        self.assertNotIn("ports.expected_only", failures(healthy() | {"net_tcp6": sdk, "sockets": owned}, "ivv"))
        self.assertIn("zion-client.service on tcp :::50052", self.fault("ports.expected_only", net_tcp6=sdk, sockets=owned))
        # Only the client may hold it.
        self.assertIn("ports.expected_only", failures(healthy() | {"net_tcp6": sdk}, "ivv"))
        # A port that is fine on loopback is not fine on the LAN.
        self.fault("ports.expected_only", net_udp=NET["net_udp"] + sock("00000000:0143", "07", 4))

    def test_error_lines(self):
        self.fault("journal.no_errors", journal=self.add_journal(entry("it broke", "a.service", 3, "a")))
        ok = self.add_journal(entry("macb ff0e0000.ethernet: GEM doesn't support hardware ptp.", prio=3, ident="kernel"))
        self.assertEqual({}, failures(healthy() | {"journal": ok}))
        self.fault("journal.no_echo", journal=self.add_journal(entry("[   45.8] a[3]: it broke", prio=3, ident="kernel")))
        # Only the kernel may be excused with the kernel's lines.
        self.fault("journal.no_errors", journal=ok.replace('"kernel"', '"webconfigd"'))

    def test_boot_budget(self):
        self.assertIn("system.boot_time", failures(healthy(), budget=40))
        self.assertIn("boot took 95 s", self.fault("system.boot_time", analyze="= 1min 35.2s\n"))

    def test_same_device(self):
        a, b = judge.Report(healthy()), healthy()
        self.assertFalse([c for c in judge.same_device(a, judge.Report(b), "zion-1") if not c.ok])
        b |= {"machine_id": "f" * 32 + "\n", "host_keys": "", "login.http": "401", "setting_get": "{}", "hostname": "zion"}
        self.assertEqual(5, len([c for c in judge.same_device(a, judge.Report(b), "zion-1") if not c.ok]))


# The "cpu" line of /proc/stat (uptime, sum of the counters) and the slow answers (asked,
# took, answered) of a real install in the emulator, where QEMU stopped its CPUs often.
FROZEN_CPU = [judge.Cpu(up, 4, ticks) for up, ticks in (
    (87.69, 29602), (111.37, 35168), (150.38, 43116), (170.87, 49908), (191.88, 55514), (215.92, 59723),
    (243.85, 61853), (273.66, 67198), (295.08, 72032), (336.56, 74769))]
FROZEN_SLOW = [(230.8, 8.1, True), (253.3, 7.6, True), (303.9, 5.9, True), (325.5, 6.1, True)]


def poll(asked, took=0.2, answered=True, phase="writing-rootfs", percent=10):
    return judge.Poll(asked, took, answered, phase, percent)


class SystemWarnings(unittest.TestCase):
    def test_every_warning_is_stored(self):
        a, b = "Dec 25 05:39:25 zion-1 kernel: one", "Dec 25 05:39:26 zion-1 chronyd[7]: two"
        old = "1\tjournal-system\tWARNING\tDec 24 01:00:00 zion-1 kernel: one\n"
        stored = lambda *lines: old + "".join(f"2\tjournal-system\tWARNING\t{l}\n" for l in lines)
        check = lambda journal, store: judge.warnings_stored("x", judge.Report({"journal_warnings": "\n".join(journal), "stored_warnings": store}))
        self.assertTrue(check([a, b, b], stored(a, b, b)).ok)
        self.assertIn("1 of 3", check([a, b, b], stored(a, b)).reason)
        self.assertIn("2 of 2", check([a, b], old).reason)      # only what an earlier start stored
        self.assertFalse(check([a], "").ok)
        self.assertFalse(check([], old).ok)


class DaemonsConfigured(unittest.TestCase):
    def check(self, *log, down=()):
        spokes = [{"name": s, "state": "ready", "live": s not in down} for s in judge.SPOKES]
        probes = {"spokes": json.dumps({"ok": True, "data": spokes}), "journal": "\n".join(json.dumps(e) for e in log)}
        return judge.daemons_configured("x", judge.Report(probes))

    def test_every_daemon_accepted_its_configuration(self):
        took = [{"MESSAGE": f"2026-12-25T07:17:53Z INFO {s}: config applied, revision 1", "_SYSTEMD_UNIT": f"instr-{s}.service"} for s in judge.SPOKES]
        self.assertTrue(self.check(*took).ok)
        self.assertIn("telemetry did not take", self.check(*took[:-1]).reason)
        self.assertIn("ota is not ready", self.check(*took, down=("ota",)).reason)
        no = {"MESSAGE": "2026-12-25T07:17:54Z ERROR istate: config rejected by logmanager: bad level", "_SYSTEMD_UNIT": "instr-istate.service"}
        self.assertIn("rejected by logmanager: bad level", self.check(*took, no).reason)
        self.assertFalse(judge.daemons_configured("x", judge.Report({})).ok)


class StatusAnswers(unittest.TestCase):
    def answers(self, polls, cpu):
        return judge.status_answers("x", polls, cpu, 5)

    def test_quick_answers_pass(self):
        self.assertEqual("ok", self.answers([poll(100, 4.9), poll(230)], FROZEN_CPU).result)

    def test_frozen_cpus_are_not_judged(self):
        c = self.answers([poll(100)] + [poll(*s) for s in FROZEN_SLOW], FROZEN_CPU)
        self.assertEqual("not judged", c.result)
        self.assertFalse(c.ok)
        self.assertRegex(c.reason, r"^not judged: the emulator froze the CPUs for 55 to 84 % .* 4 slow or missing answers of 5 \(slowest 8\.1 s")
        one = self.answers([poll(230.8, 0.1, False)], FROZEN_CPU)
        self.assertRegex(one.reason, r"froze the CPUs for 81 % .*1 without a status")

    def test_slow_with_running_cpus_is_a_fault(self):
        # The same answers, while the kernel counted 90 % and more of the time.
        ran = [judge.Cpu(c.uptime, 4, c.uptime * 400 * 0.91) for c in FROZEN_CPU]
        for p in (poll(230.8, 8.1), poll(230.8, 0.1, False)):
            c = self.answers([p], ran)
            self.assertEqual("fail", c.result)
            self.assertIn("91% of the CPU time counted", c.reason)
        # One real fault is not hidden by frozen CPUs at another time.
        mixed = FROZEN_CPU[:7] + [judge.Cpu(273.66, 4, 61853 + 11900)]
        self.assertEqual("fail", self.answers([poll(230.8, 8.1), poll(253.3, 7.6)], mixed).result)

    def test_without_snapshots_it_is_a_fault(self):
        for cpu in ([], FROZEN_CPU[:5], FROZEN_CPU[6:]):
            self.assertEqual("fail", self.answers([poll(230.8, 8.1)], cpu).result)
        self.assertEqual("fail", self.answers([], FROZEN_CPU).result)

    def test_result_is_kept(self):
        end = poll(300, phase="awaiting-reboot", percent=100)
        good = [poll(1, phase="idle", percent=0), poll(2, phase="preparing", percent=0), poll(3), poll(4, 50, False), poll(55, 8),
                poll(70, phase="finalizing", percent=80)]
        self.assertEqual("ok", judge.status_kept("x", good + [end]).result)
        self.assertEqual("ok", judge.status_kept("x", good + [poll(300, phase="failed", percent=0)]).result)
        for polls, why in (([*good], "no result"), ([*good, poll(80, 61), end], "no status for 61 s|went back"),
                           ([poll(3), poll(4, 6, False), poll(11, 6, False), poll(60, 6), end], "no status for 62 s"),
                           ([poll(3), poll(4, phase="idle", percent=0), end], "forgotten"),
                           ([poll(3), poll(4, percent=5), end], "went back"),
                           ([poll(3), poll(4, phase="preparing"), end], "went back"),
                           ([poll(3, 5, False)], "no result"), ([], "no result")):
            c = judge.status_kept("x", polls)
            self.assertEqual("fail", c.result)
            self.assertRegex(c.reason, why)


if __name__ == "__main__":
    unittest.main()
