"""Decides what is a fault in a report written by guest.sh.

Pure functions: probes in, list of Check out. A probe that is missing or timed
out is a failure, never a pass. Gap ids (G01...) are from production-plan.md,
expected values from production-contracts.md.
"""
import ipaddress
import json
import re
from collections import Counter, namedtuple

NOT_JUDGED = None        # as `ok` of a Check: neither passed nor failed, the emulator does not allow a verdict


class Check(namedtuple("Check", "name ok reason gap")):
    __slots__ = ()

    @property
    def result(self):
        return "not judged" if self.ok is NOT_JUDGED else "ok" if self.ok else "fail"

    def as_dict(self):
        return {**self._asdict(), "result": self.result}



SPOKES = "alarms backup faults hardware logmanager monitord networkd ota telemetry".split()
UNITS = (["instr-istate"] + ["instr-" + s for s in SPOKES]
         + ["webconfigd", "zion-ota-agent", "zion-apud"])
MIB = 1 << 20

# Error-level journal lines that are not faults: (identifier, message, why).
# Keep this short. Every entry needs a reason that holds on a healthy device,
# and only what the emulator causes may be excused for the emulator.
ALLOWED_ERRORS = [
    (r"^kernel$", r"^xilinx_ecdsa .*ECDSA is not supported on the platform", "emulated silicon has no ECDSA block"),
    (r"^kernel$", r"^tpm_tis_spi .*probe with driver tpm_tis_spi failed", "QEMU does not emulate the SOM's TPM"),
    (r"^kernel$", r"^macb .*GEM doesn't support hardware ptp", "QEMU's Ethernet controller has no time stamp unit"),
]

# Hardware that a board has and its emulation lacks: (board, identifier, whole
# line, what to check on a board). Not a fault, but printed as a note.
NOT_EMULATED = [
    ("kr260", "kernel", "ina260-adc 1-0040: Error configuring the device", "power sensor not in the emulator: check on a board"),
]

# Listening sockets: (protocol, port, unit, loopback only).
LISTENERS = [
    ("tcp", 80, "webconfigd.service", False),
    ("tcp", 8443, "webconfigd.service", False),
    ("udp", 68, "systemd-networkd.service", False),    # DHCP client
    ("udp", 546, "systemd-networkd.service", False),   # DHCPv6 client
    ("tcp", 53, "systemd-resolved.service", True),
    ("udp", 53, "systemd-resolved.service", True),
    ("udp", 323, "chronyd.service", True),            # chronyc
    ("tcp", 2947, None, True),                # gpsd, socket activated
]

# path: (owner, group, mode)
PERMS = {
    "/pst": ("root", "root", "755"),
    "/pst/system": ("instr-istate", "instr", "700"),
    "/pst/factory": ("instr-istate", "instr", "700"),
    "/pst/state": ("root", "instr", "755"),
    "/pst/state/logs": ("instr-logmanager", "instr", "700"),
    "/pst/backup": ("instr-backup", "instr", "700"),
    "/pst/webconfig": ("webconfig", "webconfig", "700"),
    "/pst/ssh": ("root", "root", "700"),
    "/pst/machine-id": ("root", "root", "444"),
    "/run/zion-net": ("instr-networkd", "instr", "755"),
}
for _s in SPOKES:
    if _s != "logmanager":
        PERMS["/pst/state/" + _s] = ("instr-" + _s, "instr", "700")

SOCKETS = {
    "configuration.sock": ("instr-istate", "instr-config", "660"),
    "application.sock": ("instr-istate", "instr-apps", "660"),
    "istate-ctrl.sock": ("instr-istate", None, "600"),
}
for _s in SPOKES:
    SOCKETS[_s + ".sock"] = ("instr-" + _s, "instr-istate", "660")
    SOCKETS[_s + "-ctrl.sock"] = ("instr-" + _s, None, "600")


# A line journald wrote to the kernel log and read back: "[  45.8] name[397]: ..."
ECHO = re.compile(r"\[ *\d+\.\d+\] ")


def seconds(text):
    """A systemd time span such as "1min 2.5s" or "1min 511ms"; None if it is not one."""
    unit = {"h": 3600, "min": 60, "s": 1, "ms": 0.001, "us": 0.000001}
    parts = re.findall(r"([\d.]+)(h|min|s|ms|us)\b", text)
    return sum(float(n) * unit[u] for n, u in parts) if parts else None


class Report:
    """The probe files of one boot."""

    def __init__(self, probes):
        self.probes = probes

    def text(self, name):
        return self.probes.get(name, "")

    def rc(self, name):
        try:
            return int(self.probes[name + ".rc"])
        except (KeyError, ValueError):
            return None

    def lines(self, name):
        return [l for l in self.text(name).splitlines() if l.strip()]

    def journal(self):
        out = []
        for line in self.lines("journal"):
            try:
                e = json.loads(line)
            except ValueError:
                continue
            msg = e.get("MESSAGE")
            if isinstance(msg, list):      # journald sends non-UTF-8 text as bytes
                msg = bytes(msg).decode("utf-8", "replace")
            e["MESSAGE"] = msg or ""
            out.append(e)
        return out


# -- the status answers while an update is installed (test-update) ------------------
Poll = namedtuple("Poll", "asked took answered phase percent")      # seconds of uptime, a status came or not, what it said
Cpu = namedtuple("Cpu", "uptime cpus ticks")                        # one snapshot of the "cpu" line of /proc/stat
STEPS = ("uploading", "verifying", "preparing", "writing-rootfs", "writing-boot", "finalizing")
ENDS = ("awaiting-reboot", "failed", "cancelled")
COUNTED = 0.9           # of the CPU time; with less, the emulator and not the device was slow
SILENT_S = 60


def cpu_counted(cpu, start, end):
    """The share of the CPU time around start..end that the kernel has counted as used
    or idle; None without snapshots. The kernel counts in ticks of 10 ms, and those are
    lost while the emulator stops a CPU that is at work."""
    before = [c for c in cpu if c.uptime <= start]
    after = [c for c in cpu if c.uptime >= end]
    if not before or not after or after[0].uptime <= before[-1].uptime:
        return None
    a, b = before[-1], after[0]
    return (b.ticks - a.ticks) / ((b.uptime - a.uptime) * 100 * a.cpus)


def status_answers(name, polls, cpu, allowed):
    """A slow or missing answer is a fault of the device, unless the emulator froze its CPUs then."""
    late = [p for p in polls if p.took > allowed or not p.answered]
    if not polls or not late:
        return Check(name, bool(polls), "" if polls else "the status was never asked for", "G15")
    shares = [cpu_counted(cpu, p.asked, p.asked + p.took) for p in late]
    faults = [(p, s) for p, s in zip(late, shares) if s is None or s >= COUNTED]
    if faults:
        text = "; ".join(f"{p.took:.1f} s{'' if p.answered else ' without a status'} at {p.asked:.0f} s, "
                         + ("CPU time not recorded" if s is None else f"{s:.0%} of the CPU time counted") for p, s in faults[:5])
        return Check(name, False, f"{len(faults)} of {len(polls)} status answers took over {allowed} s or came without a status: {text}", "G15")
    lost = sorted(round(100 * (1 - s)) for s in shares)
    percent = str(lost[0]) if lost[0] == lost[-1] else f"{lost[0]} to {lost[-1]}"
    return Check(name, NOT_JUDGED, f"not judged: the emulator froze the CPUs for {percent} % of the time around {len(late)} slow or missing "
                 f"answers of {len(polls)} (slowest {max(p.took for p in late):.1f} s, {sum(not p.answered for p in late)} without a status)", "G15")


def status_kept(name, polls):
    """Whatever the emulator does: the page hears something within a minute, the
    progress never goes back, and the install ends with a result."""
    wrong, since, last = [], None, None
    for p in polls:
        since = p.asked if since is None else since
        if p.asked + p.took - since > SILENT_S:
            wrong.append(f"no status for {p.asked + p.took - since:.0f} s from {since:.0f} s on")
        if not p.answered:
            continue
        since = None
        if last and p.phase not in STEPS + ENDS:
            wrong.append(f"the install was forgotten: '{p.phase}' after '{last.phase}'")
        elif last and p.phase in STEPS and (STEPS.index(p.phase), p.percent) < (STEPS.index(last.phase), 0 if p.phase != last.phase else last.percent):
            wrong.append(f"the progress went back from {last.phase} {last.percent} % to {p.phase} {p.percent} %")
        if p.phase in STEPS:
            last = p
    answered = [p for p in polls if p.answered]
    if not answered or answered[-1].phase not in ENDS:
        wrong.append(f"no result: the last status was '{answered[-1].phase if answered else 'none'}'")
    return Check(name, not wrong, "; ".join(wrong[:5]), "G15")


def warnings_stored(name, report):
    """logmanager's source journal-system holds each warning line of this start, as often as the journal."""
    want = Counter(l for l in report.lines("journal_warnings") if l.strip())
    have = Counter(l.split("\t", 3)[3] for l in report.lines("stored_warnings") if l.count("\t") >= 3)
    lost = want - have
    text = "" if want else "the journal has no warnings, or they could not be read"
    if lost:
        text = f"{lost.total()} of {want.total()} system warnings of this start are not in logmanager's journal-system: " + "; ".join(l[:120] for l in list(lost)[:4])
    return Check(name, not text, text, "G15")


def daemons_configured(name, report):
    """Every device daemon answers, and accepted every configuration it was sent in this start."""
    wrong = []
    try:
        spokes = {s["name"]: s for s in json.loads(report.text("spokes"))["data"]}
    except (ValueError, KeyError, TypeError):
        spokes = {}
    log = [(unit_of(e), e["MESSAGE"]) for e in report.journal()]
    for s in SPOKES:
        if spokes.get(s, {}).get("state") != "ready" or not spokes[s].get("live"):
            wrong.append(f"{s} is not ready")
        said = [("applied", m) for u, m in log if u == f"instr-{s}" and f"{s}: config applied" in m]
        said += [("rejected", m) for u, m in log if u == "instr-istate" and f"config rejected by {s}:" in m]
        if not any(k == "applied" for k, _ in said):
            wrong.append(f"{s} did not take a configuration")
        wrong += [m for k, m in said if k == "rejected"]
    return Check(name, not wrong, "; ".join(m[:160] for m in wrong[:5]), "G15")


def show_blocks(text):
    """`systemctl show` output for several units -> {id: {property: value}}."""
    units = {}
    for block in re.split(r"\n\s*\n", text.strip()):
        props = dict(l.split("=", 1) for l in block.splitlines() if "=" in l)
        if "Id" in props:
            units[props["Id"].removesuffix(".service")] = props
    return units


def pairs(text):
    """`lsblk -P` output -> list of dicts."""
    return [dict(re.findall(r'(\w+)="([^"]*)"', l)) for l in text.splitlines() if l.strip()]


def unit_of(entry):
    return (entry.get("UNIT") or entry.get("_SYSTEMD_UNIT") or "").removesuffix(".service")


class Judge:
    def __init__(self, report, image="production", board="kv260", budget=90, root_part=2, overload=""):
        self.r = report
        self.ivv = image == "ivv"
        self.board = board
        self.budget = budget
        self.root_part = root_part
        self.overload = overload        # why timings of this run cannot be trusted
        self.checks = []
        self.notes = []         # worth a look, but not a fault
        self.log = report.journal()

    def add(self, name, ok, reason="", gap=""):
        self.checks.append(Check(name, bool(ok), "" if ok else reason, gap))

    def run(self, actions=()):
        if self.r.text("complete").strip() != "ok":
            # Judging probes that were never taken would only bury the reason.
            self.add("report.complete", False, "the device did not finish its report, so only units and system state are judged")
            for part, needs in ((self.boot, "analyze"), (self.units, "units")):
                if self.r.text(needs).strip():
                    part()
            return self.checks
        for part in (self.boot, self.units, self.hub, self.health, self.disks,
                     self.perms, self.network, self.time, self.access,
                     self.contents, self.errors):
            part()
        if "admin" in actions:
            self.claim()
        return self.checks

    # -- system ---------------------------------------------------------------
    def boot(self):
        state = self.r.text("state").strip() or "no answer"
        self.add("system.running", state == "running", f"system state is '{state}', not 'running'")
        failed = [l.split()[0] for l in self.r.lines("failed")]
        self.add("system.failed_units", self.r.rc("failed") == 0 and not failed,
                 "failed units: " + (", ".join(failed) or "could not be listed"))
        jobs = self.r.lines("jobs")
        self.add("system.jobs", self.r.rc("jobs") == 0 and not [j for j in jobs if "No jobs" not in j],
                 "still queued after settling: " + "; ".join(" ".join(j.split()[1:]) for j in jobs[:4]))
        total = re.search(r"= (.+)", self.r.text("analyze"))
        secs = seconds(total[1]) if total else None
        self.add("system.boot_time", secs is not None and secs <= self.budget,
                 (f"UNRELIABLE, {self.overload}: " if self.overload else "")
                 + f"boot took {secs:.0f} s, budget {self.budget} s (emulated); slowest: {', '.join(self.slowest(3))}" if secs
                 else "boot never finished, no boot time")
        if secs:
            self.notes.append(f"boot took {secs:.0f} s; slowest units: {', '.join(self.slowest(6)) or 'unknown'}")
            chain = [re.sub(r"^[\s\W]*", "", l) for l in self.r.lines("critical_chain") if re.search(r"\+[\d.]+(ms|s|min)", l)]
            if chain:
                self.notes.append("boot waited for: " + " < ".join(chain[:6]))

    def slowest(self, count):
        """The units that took longest to start, as systemd-analyze blame lists them."""
        found = [m for l in self.r.lines("blame") if (m := re.match(r"\s*((?:\d+min )?[\d.]+m?s) (\S+)$", l))]
        return [f"{m[2]} {m[1]}" for m in found if not m[2].endswith(".device")][:count]

    def why(self, unit):
        """The most telling journal line of a unit that is not running."""
        best = ""
        for e in self.log:
            if unit_of(e) != unit:
                continue
            m = e["MESSAGE"]
            if re.search(r"namespacing|bind failed|Permission denied|error|fatal|cannot", m, re.I) \
                    and not m.startswith("Failed to start"):
                best = m
        return best

    def units(self):
        before = show_blocks(self.r.text("units_before"))
        after = show_blocks(self.r.text("units"))
        last = show_blocks(self.r.text("units_after"))
        down, no_pst, no_sock = [], [], []
        for u in UNITS:
            p = after.get(u)
            if not p or p.get("LoadState") != "loaded":
                self.add(f"unit.{u}.active", False, f"{u} is not installed")
                down.append(u)
                continue
            state = p.get("ActiveState")
            why = "" if state == "active" else self.why(u)
            self.add(f"unit.{u}.active", state == "active",
                     f"{u} is {state}/{p.get('SubState')}" + (f": {why}" if why else ""))
            if state != "active":
                down.append(u)
            restarts = int(p.get("NRestarts") or 0)
            grew = restarts - int(before.get(u, {}).get("NRestarts") or 0)
            self.add(f"unit.{u}.restarts", restarts == 0,
                     f"{u} restarted {restarts} times" + (f", {grew} of them after the boot settled" if grew > 0 else ""))
            if u in last and state == "active":
                self.add(f"unit.{u}.stays_up",
                         last[u].get("ActiveState") == "active" and int(last[u].get("NRestarts") or 0) == restarts,
                         f"{u} stopped or restarted while it was used")
        for e in self.log:
            u, m = unit_of(e), e["MESSAGE"]
            if u in UNITS and "namespacing: /pst" in m and u not in no_pst:
                no_pst.append(u)
            if u in UNITS and re.search(r"bind failed: Permission denied.*/run/instrumentation", m) and u not in no_sock:
                no_sock.append(u)
        self.add("pst.usable_by_units", not no_pst,
                 "units cannot start because /pst or a directory in it is missing: " + ", ".join(sorted(no_pst)), "G01")
        self.add("sockets.creatable", not no_sock,
                 "units may not create sockets in /run/instrumentation: " + ", ".join(sorted(no_sock)), "G02")
        bad = sorted({unit_of(e) for e in self.log if "//run/" in e["MESSAGE"]})
        self.add("sockets.path", not bad, "socket paths start with //run in: " + ", ".join(bad), "G03")
        self.down = down

    def hub(self):
        try:
            data = json.loads(self.r.text("spokes"))
            data = data.get("data", data) if isinstance(data, dict) else data
            live = {s["name"] for s in data if s.get("live")}
        except (ValueError, KeyError, TypeError, AttributeError):
            live = None
        missing = SPOKES if live is None else [s for s in SPOKES if s not in live]
        self.add("istate.spokes", not missing,
                 "istate_ctrl got no answer from istate" if live is None
                 else "not connected to istate: " + ", ".join(missing))
        # The same line many times within one second is a loop without back-off.
        per_second = Counter()
        for e in self.log:
            if unit_of(e) in UNITS:
                sec = int(e.get("__REALTIME_TIMESTAMP") or 0) // 1000000
                per_second[(unit_of(e), sec, re.sub(r"\d+", "#", e["MESSAGE"]))] += 1
        flood = max(per_second.items(), key=lambda kv: kv[1], default=None)
        self.add("journal.no_loops", not flood or flood[1] <= 10,
                 flood and f"{flood[0][0]} logged the same line {flood[1]} times in one second: {flood[0][2][:80]}", "G06")

    def health(self):
        text = self.r.text("health")
        first = text.splitlines()[0] if text.strip() else "no verdict"
        passed = first.startswith("PASS")
        wait = (self.r.text("health_wait").split() + ["?", "?"])[:2]
        self.add("health.pass", passed, f"/run/zion/health says after {wait[0]} s of waiting: {first}")
        if passed:
            self.notes.append(f"health was PASS {wait[0]} s after settling, {wait[1]} s after power-on")
        self.add("health.honest", not (passed and self.down),
                 f"/run/zion/health says PASS while {len(self.down)} production units are down", "G04")
        m = re.search(r"age=(-?\d+)", text)
        self.add("health.fresh", m and int(m[1]) <= 45,
                 f"/run/zion/health is {m[1]} s old; it must be rewritten every 15 s" if m
                 else "/run/zion/health does not exist", "G04")

    # -- disks ----------------------------------------------------------------
    def disks(self):
        mounts = {}
        for l in self.r.lines("mounts"):
            f = l.split()
            if len(f) >= 4:
                mounts[f[0]] = f
        blk = pairs(self.r.text("lsblk"))
        sd = [b for b in blk if re.fullmatch(r"(mmcblk\d+p|sd[a-z])\d+", b.get("NAME", ""))]
        by_num = {int(b["PARTN"]): b for b in sd if b.get("PARTN", "").isdigit()}
        disk = next((b for b in blk if sd and b.get("TYPE") == "disk"
                     and re.fullmatch(re.escape(b["NAME"]) + r"p?\d+", sd[0]["NAME"])), {})
        self.add("disk.gpt", disk.get("PTTYPE") == "gpt",
                 f"partition table is '{disk.get('PTTYPE') or 'unknown'}', not GPT", "G01")
        for num, name in ((1, "boot"), (2, "rootfs-a"), (3, "rootfs-b"), (4, "pst"), (5, "home")):
            b = by_num.get(num, {})
            self.add(f"disk.p{num}", name in (b.get("PARTLABEL"), b.get("LABEL")),
                     f"partition {num} is '{b.get('LABEL') or b.get('PARTLABEL') or 'missing'}', not '{name}'",
                     "G01" if name == "pst" else "")
        for path, num, gap in (("/", self.root_part, ""), ("/boot", 1, ""), ("/pst", 4, "G01"), ("/home", 5, "G05")):
            dev = mounts.get(path, ["", ""])[1]
            got = by_num.get(num, {}).get("NAME")
            self.add(f"mount.{path}", dev and dev == f"/dev/{got}",
                     f"{path} is not mounted" if not dev else f"{path} is on {dev}, not on partition {num}", gap)
        pst = by_num.get(4, {})
        if pst.get("LABEL") == "pst":
            size = int(pst["SIZE"])
            self.add("disk.pst_size", abs(size - 2048 * MIB) <= 64 * MIB, f"/pst is {size // MIB} MiB, not 2048", "G01")
        # /home must reach the end of the card, and its filesystem the end of /home.
        home = next((b for b in sd if b.get("LABEL") == "home"), None)
        if home and disk:
            size, free = int(home["SIZE"]), int(disk["SIZE"]) - int(home["START"] or 0) * 512
            fs = next((int(l.split()[1]) for l in self.r.lines("df") if l.split()[0] == "/home"), 0)
            self.add("home.partition_grown", size >= free - 64 * MIB,
                     f"/home partition is {size // MIB} MiB, but the card has room for {free // MIB} MiB", "G05")
            self.add("home.filesystem_grown", fs >= free * 0.93,
                     f"/home filesystem is {fs // MIB} MiB, but the card has room for {free // MIB} MiB", "G05")
        else:
            self.add("home.partition_grown", False, "no partition labelled home", "G05")

    def perms(self):
        got = {}
        for l in self.r.lines("perms") + self.r.lines("pst_files"):
            f = l.split("|")
            if len(f) == 5:
                got[f[0]] = f[1:]
        no_pst = "/pst" not in got
        self.add("perm.pst_tree", not no_pst, "/pst does not exist, so nothing in it can be right", "G32")
        for path, (user, group, mode) in PERMS.items():
            if no_pst and path.startswith("/pst/"):
                continue
            g = got.get(path)
            gap = "G01" if path == "/pst" else "G15" if path in ("/pst/webconfig", "/pst/ssh", "/pst/machine-id") else "G32"
            self.add(f"perm.{path}", g and g[:3] == [user, group, mode],
                     f"{path} is {g[0]}:{g[1]} {g[2]}, not {user}:{group} {mode}" if g else f"{path} does not exist", gap)
        g = got.get("/run/instrumentation")
        self.add("perm./run/instrumentation", g and g[:3] == ["instr-istate", "instr", "1775"],
                 f"/run/instrumentation is {g[0]}:{g[1]} {g[2]}, not instr-istate:instr 1775" if g
                 else "/run/instrumentation does not exist", "G02")
        bad, missing = [], []
        for name, (user, group, mode) in SOCKETS.items():
            g = got.get("/run/instrumentation/" + name)
            if not g:
                missing.append(name)
            elif g[0] != user or (group and g[1] != group) or g[2] != mode:
                bad.append(f"{name} {g[0]}:{g[1]} {g[2]}")
        self.add("sockets.exist", not missing, f"{len(missing)} of {len(SOCKETS)} sockets missing: " + ", ".join(missing[:4]), "G02")
        self.add("sockets.owners", not bad, "wrong owner or mode: " + "; ".join(bad[:4]), "G33")
        open_ = [f"{p} ({g[2]})" for p, g in sorted(got.items())
                 if p.startswith("/pst/") and g[3].startswith("regular") and int(g[2], 8) & 0o077
                 and p != "/pst/machine-id" and not p.endswith(".pub")]
        self.add("perm.pst_files", not open_,
                 f"{len(open_)} files in /pst can be read by others: " + ", ".join(open_[:3]), "G32")
        groups = dict(l.split(": ", 1) for l in self.r.lines("groups") if ": " in l)
        def member(user, grp):
            return grp in groups.get(user, "").split()
        self.add("groups.webconfig", member("webconfig", "instr-config"), "webconfig is not in group instr-config", "G11")
        self.add("groups.ota", member("instr-ota", "zion-ota") and not member("instr-istate", "zion-ota"),
                 "group zion-ota must have instr-ota in it and not instr-istate", "G36")

    def listeners(self):
        """(protocol, address, port, unit) of every listening socket."""
        owner = {}
        for inode, unit in (l.split(" ", 1) for l in self.r.lines("sockets") if " " in l):
            if owner.get(inode) in (None, "init.scope"):    # systemd holds activated sockets too
                owner[inode] = unit
        out = []
        for proto in ("tcp", "tcp6", "udp", "udp6"):
            for l in self.r.lines("net_" + proto)[1:]:
                f = l.split()
                if len(f) < 10 or f[3] != ("0A" if proto.startswith("tcp") else "07"):
                    continue
                addr, port = f[1].split(":")
                raw = b"".join(bytes.fromhex(addr[i:i + 8])[::-1] for i in range(0, len(addr), 8))
                out.append((proto[:3], str(ipaddress.ip_address(raw)), int(port, 16), owner.get(f[9], "?")))
        return out

    # -- network ----------------------------------------------------------------
    def network(self):
        unexpected, seen = [], set()
        for proto, addr, port, proc in self.listeners():
            loop = addr.startswith("127.") or addr == "::1"
            seen.add((proto, port))
            if not any((proto, port) == (lp, lport) and name in (None, proc) and (loop or not lo)
                       for lp, lport, name, lo in LISTENERS) and not (self.ivv and (
                           (proto, port) == ("tcp", 22) or (proto, port, proc) == ("tcp", 50052, "zion-client.service"))):
                unexpected.append(f"{proc} on {proto} {addr}:{port}")
        self.add("ports.https_listening", ("tcp", 8443) in seen, "nothing listens on 8443")
        if self.r.rc("sockets") != 0:       # no owners: says nothing about the image
            seen, unexpected = set(), []
        self.add("ports.expected_only", seen and not unexpected,
                 "unexpected listeners: " + (", ".join(unexpected) or "could not be listed"),
                 "G29" if any(u.endswith(":22") for u in unexpected) else "")
        if not self.ivv:
            # Also not for a moment: a socket that opens and is closed again was reachable.
            why = []
            if any(port == 22 for _, _, port, _ in self.listeners()):
                why.append("something listens on port 22")
            if any(re.match(r"Listening on .*(sshd\.socket|OpenSSH|SSH)", e["MESSAGE"]) for e in self.log):
                why.append("sshd.socket was opened during the boot")
            why += [f"{f[0]} is enabled" for l in self.r.lines("unit_files")
                    if (f := l.split())[0] in ("sshd.socket", "sshd.service", "ssh.socket", "ssh.service") and f[1:2] == ["enabled"]]
            self.add("ports.no_ssh", self.r.rc("unit_files") == 0 and not why,
                     "SSH must be off until it is enabled in the settings: " + ("; ".join(why) or "the units could not be read"), "G29")
        bad = []
        for l in self.r.lines("http80"):
            f = l.split()
            if len(f) < 3 or f[1] not in ("301", "302", "307", "308") or not re.match(r"https://[^/]+:8443", f[2]):
                bad.append(f"{f[0]} gave {f[1] if len(f) > 1 else 'nothing'}")
        self.add("http.redirects_only", len(self.r.lines("http80")) == 3 and not bad,
                 "port 80 does not just redirect to https on 8443: " + ", ".join(bad), "G31")
        code = self.r.text("https").strip()
        self.add("https.works", code == "200", f"https on 8443 answered {code or 'nothing'}")
        for name, what in (("nft", "an nftables ruleset with ct, nat and reject"), ("wireguard", "a WireGuard device"),
                           ("bond", "a bond device"), ("vlan", "a VLAN device")):
            err = (self.r.lines(name) or ["no output"])[0]
            self.add(f"kernel.{name}", self.r.rc(name) == 0, f"cannot create {what}: {err}", "G09")

    # -- time, access, contents ---------------------------------------------------
    def time(self):
        ts = self.r.text("timesyncd")
        self.add("time.no_timesyncd", "LoadState=not-found" in ts or "LoadState=masked" in ts,
                 "systemd-timesyncd is installed next to chrony", "G13")
        self.add("time.chronyd", self.r.text("chronyd").strip() == "active", "chronyd is not running", "G13")
        self.add("time.chronyc", self.r.rc("chronyc") == 0 and "Reference ID" in self.r.text("chronyc"),
                 "chronyc is not installed" if self.r.rc("chronyc") == 127 else "chronyd does not answer chronyc", "G13")
        self.add("time.chrony_sourcedir", "/run/zion-net/chrony" in self.r.text("chrony_conf"),
                 "chrony.conf has no 'sourcedir /run/zion-net/chrony'", "G13")

    def access(self):
        pw = dict(l.split()[:2] for l in self.r.lines("passwords") if len(l.split()) == 2)
        usable = [u for u, s in sorted(pw.items()) if s != "locked"]
        if self.ivv:
            usable = [u for u in usable if u != "zion"]
        self.add("access.no_passwords", pw and not usable,
                 "accounts with a usable password: " + (", ".join(usable) or "could not be read"), "G29")
        conf = self.r.text("sshd_conf")
        self.add("access.sshd_config", "/run/zion-net/sshd/" in conf and "/usr/libexec/zion-authorized-keys" in conf,
                 "sshd_config lacks the zion-net Include or AuthorizedKeysCommand", "G29")
        ids = self.r.lines("machine_id")
        self.add("identity.machine_id", len(ids) == 2 and re.fullmatch("[0-9a-f]{32}", ids[0]) and ids[0] == ids[1],
                 "/etc/machine-id is not the one kept in /pst", "G15")

    def contents(self):
        if not self.ivv:
            tools = self.r.lines("debug_tools")
            self.add("image.no_debug_tools", not tools, "debug tools in the production image: " + ", ".join(tools[:5]), "G34")
        files = {l.split()[0] for l in self.r.lines("unit_files") if l.split()[1:2] != ["masked"]}
        extra = sorted(f for f in files if re.match(r"(nfs-server|nfs-mountd|rpc-statd|rpcbind|iptables|ip6tables)\.service$", f))
        self.add("image.no_extra_services", files and not extra,
                 "units that should not ship: " + (", ".join(extra) or "could not be read"), "G34")
        names = sorted({m[0] for e in self.log for m in [re.search(r"\b(Arches|Acadia\w*|Orin)\b", e["MESSAGE"])] if m})
        self.add("image.product_names", not names, "other product names in the journal: " + ", ".join(names), "G38")
        fake = [e["MESSAGE"] for e in self.log if re.search(r"mock .*backend|fabricated", e["MESSAGE"])]
        self.add("image.no_invented_data", not fake, "webconfigd shows invented update data", "G14")

    def errors(self):
        self.add("journal.readable", len(self.log) > 100, f"only {len(self.log)} journal lines could be read")
        echo = sum(1 for e in self.log if e.get("SYSLOG_IDENTIFIER") == "kernel" and ECHO.match(e["MESSAGE"]))
        self.add("journal.no_echo", not echo,
                 f"{echo} kernel lines are journald reading back what it forwarded itself (ForwardToKMsg)")
        kinds = Counter()
        for e in self.log:
            if e.get("SYSLOG_IDENTIFIER") == "kernel" and ECHO.match(e["MESSAGE"]):
                continue            # the original line is judged
            if int(e.get("PRIORITY") or 6) > 3 or unit_of(e) == "zion-boottest":
                continue
            ident = e.get("SYSLOG_IDENTIFIER") or "?"
            msg = e["MESSAGE"].strip()
            if any(re.search(i, ident) and re.search(m, msg) for i, m, _ in ALLOWED_ERRORS):
                continue
            if missing := next((why for b, i, line, why in NOT_EMULATED if (b, i, line) == (self.board, ident, msg)), None):
                if missing not in self.notes:
                    self.notes.append(missing)
                continue
            kinds[f"{ident}: {re.sub(chr(92) + 'd+', '#', msg)[:140]}"] += 1
        self.add("journal.no_errors", not kinds,
                 f"{sum(kinds.values())} error lines of {len(kinds)} kinds: "
                 + "; ".join(f"{k} (x{n})" for k, n in kinds.most_common(5)))
        self.error_kinds = kinds
        self.warnings()

    def warnings(self):
        """Warning lines that say a protection or a name server is not what it should be."""
        ignored, servers = {}, set()
        for e in self.log:
            m = e["MESSAGE"]
            if x := re.search(r"\b(Protect\w+|Private\w+|Restrict\w+)=\S*.*(not support|ignoring|proceeding without)", m, re.I):
                unit = re.search(r"([\w@.-]+)\.service: ", m)
                ignored.setdefault(x[1], set()).add(unit[1] if unit else unit_of(e))
            # The emulator's own name server (10.0.2.3) cannot answer, any other one should.
            if (x := re.search(r"degraded feature set .* for DNS server ([0-9a-fA-F.:]+)", m)) and \
                    x[1].rstrip(".") not in ("10.0.2.3", "fec0::3"):
                servers.add(x[1].rstrip("."))
        for option, units in sorted(ignored.items()):
            self.notes.append(f"the kernel cannot do {option}=, so these units run without it: " + ", ".join(sorted(units)))
        if servers:
            self.notes.append("systemd-resolved has trouble with name servers the emulator did not hand out: " + ", ".join(sorted(servers)))

    # -- operator actions ---------------------------------------------------------
    def http(self, name):
        return self.r.text(name + ".http").strip()

    def claim(self):
        got = self.r.lines("setup_code")
        ok = len(got) == 2 and got[0] == "webconfig|webconfig|600" and re.fullmatch(r"[0-9A-Za-z-]{10,}", got[1])
        self.add("claim.setup_code", ok, "no setup code in /pst/webconfig/setup-code"
                 if len(got) < 2 or self.r.rc("setup_code") else "setup code has the wrong owner, mode or form", "G30")
        shown = self.r.text("console_setup_code")
        self.add("claim.code_on_console", len(got) == 2 and shown == got[1],
                 "the serial console does not show the current setup code", "G30")
        for name, what in (("claim_nocode", "without a setup code"), ("claim_wrongcode", "with a wrong setup code")):
            code = self.http(name)
            self.add(f"claim.refused_{name[6:]}", re.fullmatch("4..", code),
                     f"claiming the device {what} answered {code or 'nothing'}, not a refusal", "G30")
        code = self.http("claim")
        self.add("claim.works", code == "200",
                 f"creating the admin account with the setup code answered {code or 'nothing'}: {self.r.text('claim')[:120]}", "G30")
        self.add("claim.code_deleted", code == "200" and self.r.rc("setup_code_after") not in (0, None),
                 "the setup code is still there after it was used" if code == "200" else "no claim, so nothing to check", "G30")
        self.setting()

    def setting(self):
        steps = [("setting_get", "reading"), ("setting_put", "changing")]
        if self.http("setting_confirm"):
            steps.append(("setting_confirm", "confirming"))
        for name, what in steps:
            code = self.http(name)
            self.add(f"setting.{name[8:]}", re.fullmatch("2..", code),
                     f"{what} the device settings answered {code or 'nothing'}: {self.r.text(name)[:140]}", "G10")
        want, got = self.r.text("hostname_wanted").strip(), self.r.text("hostname").strip()
        why = next((e["MESSAGE"][:300] for e in reversed(self.log) if want and want in e["MESSAGE"] and "ERROR" in e["MESSAGE"]), "")
        self.add("setting.applied", want and got == want, f"the web interface accepted the host name '{want}', but the device is still '{got}'"
                 + (f": {why}" if why else ""), "G10")


def from_outside(console, disk, image="production"):
    """What can be judged without the device's own report: from the console text
    and from the disk after the run was stopped (Lab.look_at_disk). Same check
    names as in Judge. Nothing is judged from data that is missing."""
    out = []
    def add(name, ok, reason, gap=""):
        out.append(Check(name, bool(ok), "" if ok else reason, gap))
    text = re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", console)
    failed = sorted(set(re.findall(r"\[FAILED\] Failed to start (.+?)\.?\s*$", text, re.M)))
    if "systemd[1]:" in text or "Welcome to" in text:
        add("system.failed_units", not failed, "failed on the console: " + "; ".join(failed))
        names = sorted(set(re.findall(r"\b(?:Arches|Acadia\w*|Orin)\b", text)))
        add("image.product_names", not names, "other product names on the console: " + ", ".join(names), "G38")
    if disk.get("table"):
        add("disk.gpt", disk["table"] == "gpt", f"partition table is '{disk['table']}', not GPT", "G01")
        for num, name in ((1, "boot"), (2, "rootfs-a"), (3, "rootfs-b"), (4, "pst"), (5, "home")):
            got = disk["labels"].get(num, ())
            add(f"disk.p{num}", name in got, f"partition {num} is '{next(filter(None, got), 'missing')}', not '{name}'",
                "G01" if name == "pst" else "")
        num = next((n for n, l in disk["labels"].items() if "home" in l), None)
        if num and re.search(r"Reached target .*Multi-User|Finished .*(Initialise|grow) /home", text):     # grown by then
            start, size = disk["parts"][num]
            free = disk["size"] - start
            add("home.partition_grown", size >= free - 64 * MIB,
                f"/home partition is {size // MIB} MiB, but the card has room for {free // MIB} MiB", "G05")
    if image != "ivv":
        why = []
        if re.search(r"Listening on .*(sshd\.socket|OpenSSH|SSH)", text):
            why.append("sshd.socket was opened during the boot")
        if "sshd.socket" in disk.get("sockets", ""):
            why.append("sshd.socket is enabled")
        if disk.get("sockets") or why:
            add("ports.no_ssh", not why, "SSH must be off until it is enabled in the settings: " + "; ".join(why), "G29")
    accounts = dict(l.split(":")[:2] for l in disk.get("shadow", "").splitlines() if l.count(":") >= 7)
    if accounts:
        usable = sorted(u for u, h in accounts.items() if not h.startswith(("*", "!")) and not (image == "ivv" and u == "zion"))
        add("access.no_passwords", not usable, "accounts with a usable password: " + ", ".join(usable), "G29")
    return out


def same_device(first, later, hostname):
    """Checks that a later boot is still the same, claimed, configured device."""
    out = []
    def add(name, ok, reason, gap="G15"):
        out.append(Check(name, bool(ok), "" if ok else reason, gap))
    a, b = first.lines("machine_id"), later.lines("machine_id")
    add("persist.machine_id", a and a == b, "machine-id changed or is missing from /pst")
    a, b = first.text("host_keys"), later.text("host_keys")
    add("persist.host_keys", first.rc("host_keys") == 0 and a == b, "SSH host keys changed or are missing from /pst/ssh")
    code = later.text("login.http").strip()
    add("persist.admin_account", code == "200", f"login with the account made on the first boot answered {code or 'nothing'}")
    add("persist.setting_stored", f'"hostname":"{hostname}"' in later.text("setting_get"), "the changed setting is no longer stored")
    got = later.text("hostname").strip()
    add("persist.setting_applied", got == hostname, f"hostname is '{got}', not the configured '{hostname}'")
    return out
