#!/usr/bin/env python3
"""Run a built Zion image in QEMU against a real Zion-HQ stack, end to end.

Called by `make test-device-hq`. Needs python3, Docker, the kas container image
and a Zion-HQ checkout. The device is used only through its web interface, HQ
only through its web API. HQ's database is read to count frames, and changed
once: to forge a configuration that HQ did not sign.

The image is booted as in `make test-boot`: a scratch copy with one test unit
that collects logs. HQ is Zion-HQ's production stack with generated secrets, in
its own compose project. Both are removed at the end. The results are in
report.json, next to the logs of the device and of HQ.

QEMU does not restart in place: "restart" is a shutdown and a new power-up.
"""
import argparse
import importlib.util
import json
import os
import re
import secrets
import signal
import subprocess
import sys
import threading
import time
import traceback
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE / "hqtest"))
import hq  # noqa: E402

_spec = importlib.util.spec_from_file_location("test_boot", HERE / "test-boot.py")
test_boot = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(test_boot)
say = test_boot.say

TELEMETRY_INTERVAL_S = 30       # system/defaults/telemetry of Zion-Instrumentation
ONLINE_WITHIN_S = 60            # production-plan.md: online within 60 s
OFFLINE_WITHIN_S = 75           # HQ: two missed heartbeats of 30 s, looked at every 10 s


class Stop(Exception):
    """A step failed that everything after it needs."""


class Checks:
    def __init__(self):
        self.items = []

    def __call__(self, name, ok, detail="", essential=False):
        self.items.append({"name": name, "ok": bool(ok), "detail": str(detail)[:1000]})
        say(f"  {'ok  ' if ok else 'FAIL'} {name}{f': {detail}' if detail != '' else ''}"[:400])
        if essential and not ok:
            raise Stop(name)
        return ok

    def wait(self, name, probe, seconds, essential=False):
        """probe() -> (reached, what it saw). The time it took is reported."""
        t0 = time.monotonic()
        while True:
            try:
                ok, seen = probe()
            except (hq.HqError, OSError, DeviceError) as e:
                ok, seen = False, f"{type(e).__name__}: {e}"
            took = time.monotonic() - t0
            if ok or took > seconds:
                return self(name, ok, f"{'after' if ok else 'not within'} {took if ok else seconds:.0f} s; {seen}", essential)
            time.sleep(2)

    @property
    def failed(self):
        return [c for c in self.items if not c["ok"]]


class DeviceError(Exception):
    pass


class Device:
    """The operator's session on the device's web interface."""

    def __init__(self, container):
        self.container, self.cookie = container, None

    def _send(self, method, path, body, headers, timeout):
        if self.cookie:
            headers = {**headers, "cookie": self.cookie}
        r = subprocess.run(["docker", "exec", "-i", self.container, "python3", "/hqtest/relay.py"], capture_output=True, text=True,
                           input=json.dumps({"method": method, "path": path, "body": body, "headers": headers, "timeout": timeout}))
        if r.returncode:
            raise DeviceError(f"{method} {path}: {test_boot.last_line(r.stderr.encode())}")
        answer = json.loads(r.stdout)
        if answer["cookie"]:
            self.cookie = answer["cookie"].split(";")[0]
        return answer["status"], answer["body"]

    def call(self, method, path, data=None, timeout=60):
        """(status, parsed body)"""
        _, who = self._send("GET", "/api/v1/auth/whoami", None, {}, timeout)
        status, text = self._send(method, "/api/v1" + path, None if data is None else json.dumps(data),
                                  {"x-csrf-token": json.loads(who)["csrf"]}, timeout)
        try:
            return status, json.loads(text)
        except ValueError:
            return status, {"text": text}

    def get(self, path):
        status, body = self.call("GET", path)
        if status != 200:
            raise DeviceError(f"GET {path}: {status} {body}")
        return body


class Lab(test_boot.Lab):
    """test-boot's lab, with the device on HQ's network and a flow of our own."""

    def __init__(self, args, network):
        super().__init__(args)
        self.network, self.flow, self.thread = network, None, None

    def docker(self, *cmd, name=None, stdin=False):
        line = super().docker(*cmd, name=name, stdin=stdin)
        if name == self.name:       # the device itself; the tools stay without a network
            line[line.index("--network") + 1] = self.network
            at = line.index("--entrypoint")
            line[at:at] = ["-v", f"{HERE / 'hqtest'}:/hqtest:ro"]
        return line

    def plan(self, actions):
        super().plan(actions)
        with open(self.work / "plan", "a") as f:
            f.write(f"OPERATOR_WAIT={self.args.timeout}\n")

    def operator(self, actions, console):
        # In a thread: the caller goes on reading the console meanwhile, or the
        # device would stand still once the pipe is full.
        def run():
            try:
                self.flow(console)
            finally:
                subprocess.run(["docker", "exec", "-d", self.name, "python3", "/inject/client.py", "--done", self.token], capture_output=True)
        self.thread = threading.Thread(target=run, daemon=True)
        self.thread.start()
        return {}

    def cable(self, connected):
        subprocess.run(["docker", "network", "connect" if connected else "disconnect", self.network, self.name], check=True, capture_output=True)


class Test:
    def __init__(self, lab, stack):
        self.lab, self.stack, self.check = lab, stack, Checks()
        self.browser = None
        self.device = Device(lab.name)
        self.account = {"username": "operator", "password": secrets.token_hex(12)}
        self.id = None
        self.name = "device-" + secrets.token_hex(3)
        self.hostname = "zion-hq-" + secrets.token_hex(3)

    # -- small helpers --------------------------------------------------------------
    def hq(self, method, path, data=None, **kw):
        return self.browser.api(method, f"/devices/{self.id}{path}", data, **kw)

    def link(self):
        return self.device.get("/hq/link")

    def online_everywhere(self):
        link, seen = self.link(), self.hq("GET", "")
        return link["state"] == "online" and seen["online"], f"device says {link['state']} {link['last_error']}, HQ says online={seen['online']}"

    def pair(self, token, ca):
        t0 = time.monotonic()
        status, body = self.device.call("POST", "/hq/pair", {"endpoint": hq.GATEWAY, "pairing_token": token, "ca_pem": ca}, timeout=90)
        return status, body, f"{status} {json.dumps(body)[:200]} in {time.monotonic() - t0:.0f} s"

    def telemetry_since(self, t):
        """Samples recorded after t (HQ's clock, seconds): [(epoch seconds, metric)]"""
        rows = self.stack.sql("SELECT extract(epoch FROM recorded_at), metric FROM telemetry_sample "
                              f"WHERE device_id = '{self.id}' AND recorded_at > to_timestamp({t}) ORDER BY 1")
        return [(float(a), b) for a, b in rows]

    def exactly_once(self, label):
        """Every durable frame up to the newest arrived, none is stored twice."""
        rows = self.stack.sql(f"SELECT spool_epoch, count(*), min(seq), max(seq), count(reject_reason) FROM device_frame_receipt "
                              f"WHERE device_id = '{self.id}' GROUP BY 1")
        self.check(f"{label}: no frame is missing", len(rows) == 1 and int(rows[0][2]) == 1 and int(rows[0][1]) == int(rows[0][3]),
                   "; ".join(f"epoch {r[0][:8]}: {r[1]} frames, seq {r[2]} to {r[3]}" for r in rows))
        self.check(f"{label}: HQ refused no frame", all(r[4] == "0" for r in rows), self.stack.sql(
            f"SELECT DISTINCT reject_reason FROM device_frame_receipt WHERE device_id = '{self.id}' AND reject_reason IS NOT NULL") or "")
        twice = self.stack.sql(f"SELECT metric, tags, recorded_at, count(*) FROM telemetry_sample WHERE device_id = '{self.id}' "
                               "GROUP BY 1, 2, 3 HAVING count(*) > 1 LIMIT 3")
        self.check(f"{label}: no sample is stored twice", not twice, twice or "")

    def push(self, documents):
        base = self.hq("GET", "/config")["latest_revision"]
        return self.hq("POST", "/config", {"base_revision": base, "documents": documents})

    def push_result(self, push, wanted):
        def probe():
            row = next(p for p in self.hq("GET", "/config")["items"] if p["id"] == push["id"])
            return row["status"] == wanted, f"revision {row['revision']} is {row['status']} {row['error'] or ''} {row['kept_local_paths'] or ''}".strip()
        return probe

    def device_hostname(self):
        return self.device.get("/settings")["settings"]["hostname"]

    # -- first power-up ---------------------------------------------------------------
    def first_boot(self, console):
        check = self.check
        codes = test_boot.SETUP_CODE.findall(console)
        check("setup code is on the serial console", codes, essential=True)
        status, body = self.device.call("POST", "/auth/first-boot", {**self.account, "setup_code": codes[-1].decode()})
        check("operator claims the device", status == 200, f"{status} {body}" if status != 200 else "", essential=True)
        check("a new device is not paired", self.link()["state"] == "unpaired", self.link())

        made = self.browser.api("POST", "/devices", {"name": self.name})
        self.id, token = made["device"]["id"], made["pairing_token"]
        self.negative_pairing(token)

        status, body, seen = self.pair(token, self.stack.ca)
        check("device pairs with HQ", status == 200 and body.get("device_id") == self.id, seen, essential=True)
        check.wait("device is online in HQ", self.online_everywhere, ONLINE_WITHIN_S, essential=True)
        status, body, seen = self.pair(token, self.stack.ca)
        check("a paired device refuses to pair again", status == 422 and body.get("error_code") == "already-paired", seen)

        def identity():
            d = self.hq("GET", "")
            return d["identity_at"] and d["os_version"] and d["suite_version"] and d["boot_count"], {k: d[k] for k in (
                "os_version", "suite_version", "boot_count")}
        check.wait("HQ knows the device's software", identity, 30)
        d = self.hq("GET", "")
        check("HQ knows the device's host name", d["hostname"], repr(d["hostname"]))
        check("HQ knows the board and the serial number", d["board"] and d["serial"], f"board {d['board']!r}, serial {d['serial']!r}")
        check.wait("telemetry arrives", lambda: (bool(s := self.hq("GET", "/telemetry")), f"{len(s)} metrics: {', '.join(sorted(s))[:200]}"),
                   4 * TELEMETRY_INTERVAL_S)
        check.wait("a health report arrives", lambda: (bool(h := self.hq("GET", "/health")["items"]), h[0] if h else "none"), 4 * TELEMETRY_INTERVAL_S)

        self.config_push()
        self.backup()
        self.forged_config()
        self.cut()

    def negative_pairing(self, token):
        check = self.check
        status, body, seen = self.pair("wrong-" + secrets.token_hex(16), self.stack.ca)
        check("wrong pairing code is refused", status == 422 and body.get("error_code") == "token-invalid", seen)
        status, body, seen = self.pair(token, self.stack.other_ca)
        check("HQ with a certificate of another CA is refused", status == 422 and body.get("error_code") == "tls", seen)
        status, body, seen = self.pair(token, "")
        check("HQ with a private CA is refused without that CA", status == 422 and body.get("error_code") == "tls", seen)
        check("still not paired", self.link()["state"] == "unpaired", self.link())
        check("the pairing code was not used up", self.hq("GET", "")["pairing_state"] == "pending")

    def config_push(self):
        before = self.device_hostname()
        push = self.push({"networkd": f"hostname: {self.hostname}\n"})
        self.check.wait("HQ sets the host name: the device reports it applied", self.push_result(push, "applied"), 90)
        self.check.wait("the device has the new host name", lambda: ((n := self.device_hostname()) == self.hostname, f"{before!r} -> {n!r}"), 30)
        self.check("the device knows the revision", self.link()["config_revision"] == push["revision"], self.link()["config_revision"])

    def forged_config(self):
        """Settings that were changed after HQ signed them must not be applied."""
        forged = self.hostname[:-1] + ("x" if self.hostname[-1] != "x" else "y")
        before = self.link()["config_revision"]
        self.stack.compose("stop", "gateway")
        push = self.push({"networkd": f"hostname: {forged[:-1]}z\n"})
        old, new = (forged[:-1] + "z").encode().hex(), forged.encode().hex()
        rows = self.stack.sql(f"UPDATE config_push SET payload = decode(replace(encode(payload, 'hex'), '{old}', '{new}'), 'hex') "
                              f"WHERE id = '{push['id']}' AND position('{old}' IN encode(payload, 'hex')) > 0 RETURNING revision")
        self.check("(forged one config push in HQ's database)", rows[:1] == [[str(push["revision"])]], rows)
        self.stack.compose("up", "-d", "--wait", "gateway")
        self.check.wait("device is back after HQ's gateway restarted", self.online_everywhere, 120, essential=True)
        self.check.wait("a forged config is refused and reported", self.push_result(push, "rejected"), 90)
        self.check("the forged host name was not set", self.device_hostname() != forged, self.device_hostname())
        self.check("the config revision did not move", self.link()["config_revision"] == before, self.link()["config_revision"])

    def backup(self):
        command = self.hq("POST", "/backups")["command_id"]

        def result():
            row = next(c for c in self.hq("GET", "/commands")["items"] if c["command_id"] == command)
            if row["status"] in ("failed", "expired", "cancelled"):
                raise Stop(f"backup command {row['status']}: {row['error']}")
            return row["status"] == "succeeded", f"command is {row['status']}, sent {row['attempts']} times"
        try:
            self.check.wait("a backup command from HQ runs and its result comes back", result, 180)
        except Stop as e:
            self.check("a backup command from HQ runs and its result comes back", False, e)
            return
        rows = self.stack.sql(f"SELECT storage_url, size_bytes, completed_at IS NOT NULL FROM backup WHERE device_id = '{self.id}'")
        self.check("HQ lists one finished backup", len(rows) == 1 and rows[0][2] == "t", rows)
        if rows:
            size = self.stack.object_size(rows[0][0])
            self.check("the backup is in object storage", size > 0 and size == int(rows[0][1]), f"{size} bytes stored, {rows[0][1]} announced")

    def cut(self):
        """No network for a while: what happens meanwhile arrives later, once."""
        check = self.check
        t0 = time.time()
        self.lab.cable(False)
        changes = []
        for i in range(3):          # each makes two events with an id of its own
            status, body = self.device.call("PUT", "/settings", {"dns": {"search": [f"cut{i}.test"]}})
            change = (body.get("pending") or {}).get("change_id")
            if not check(f"setting {i + 1} changed on the device without a network", status == 200 and change, f"{status} {body}"):
                continue

            def confirmed():
                status, body = self.device.call("POST", "/settings/confirm", {"change_id": change})
                return status == 200, f"{status} {body}"
            if check.wait("… and confirmed", confirmed, 40):
                changes.append(change)
        check.wait("HQ shows the device offline", lambda: (not (d := self.hq("GET", ""))["online"], f"last seen {d['last_seen_at']}"), OFFLINE_WITHIN_S)
        check.wait("the device knows that it is offline", lambda: ((l := self.link())["state"] in ("offline", "connecting"), f"{l['state']}: {l['last_error']}"), 240)
        time.sleep(max(0, t0 + 6 * TELEMETRY_INTERVAL_S - time.time()))
        pending = self.link()["spool_pending"]
        check("the device keeps frames for HQ", pending > 0, f"{pending} frames")
        before = len(self.telemetry_since(t0 + 5))
        check("HQ got nothing meanwhile", before == 0, f"{before} samples")
        t1 = time.time()
        self.lab.cable(True)
        check.wait("the device is back online by itself", self.online_everywhere, 120, essential=True)
        check.wait("the device has nothing left to send", lambda: ((n := self.link()["spool_pending"]) == 0, f"{n} frames"), 60)

        times = sorted({t for t, _ in self.telemetry_since(t0 - 2 * TELEMETRY_INTERVAL_S)})
        gaps = [b - a for a, b in zip(times, times[1:])]
        check("telemetry has no hole over the cut", gaps and max(gaps) < 2 * TELEMETRY_INTERVAL_S and times[0] < t0 and times[-1] > t1 - 2 * TELEMETRY_INTERVAL_S,
              f"{len(times)} points over a cut of {t1 - t0:.0f} s, longest gap {max(gaps, default=0):.0f} s")
        events = [e["detail"] for e in self.hq("GET", "/events?limit=200")["items"] if e["kind"] == "config_change"]
        for change in changes:
            states = sorted(e.get("state", "?") for e in events if e.get("change_id") == change)
            check(f"both events of change {change[:8]} arrived once", states == ["confirmed", "pending"], states)
        self.exactly_once("after the cut")

    # -- second power-up ----------------------------------------------------------------
    def second_boot(self, console):
        check = self.check
        self.device = Device(self.lab.name)
        status, body = self.device.call("POST", "/auth/login", self.account)
        check("operator signs in after the restart", status == 200, body if status != 200 else "", essential=True)
        link = self.link()
        check("the device is still paired with the same HQ", link["device_id"] == self.id and link["endpoint"] == hq.GATEWAY, link)
        check.wait("it is online again without help", self.online_everywhere, ONLINE_WITHIN_S)
        check("it kept the host name HQ set", self.device_hostname() == self.hostname, self.device_hostname())
        t0 = time.time()
        check.wait("new telemetry arrives", lambda: (bool(s := self.telemetry_since(t0)), f"{len(s)} samples"), 4 * TELEMETRY_INTERVAL_S)
        check.wait("the device has nothing left to send", lambda: ((n := self.link()["spool_pending"]) == 0, f"{n} frames"), 60)
        self.exactly_once("after the restart")

        status, body = self.device.call("POST", "/hq/unpair", {})
        check("operator unpairs the device", status == 200, f"{status} {body}")
        link = self.link()
        check("nothing of the pairing is left", link["state"] == "unpaired" and not link["device_id"] and link["spool_pending"] == 0, link)
        check.wait("HQ shows the device offline", lambda: (not (d := self.hq("GET", ""))["online"], f"last seen {d['last_seen_at']}"), OFFLINE_WITHIN_S)
        seen = self.hq("GET", "")["last_seen_at"]
        time.sleep(2 * TELEMETRY_INTERVAL_S)
        check("it stays away", self.hq("GET", "")["last_seen_at"] == seen and self.link()["state"] == "unpaired", seen)

    # -- running it -----------------------------------------------------------------------
    def power_up(self, label, title, flow):
        say(f"\n== {title}")

        def guarded(console):
            try:
                flow(console)
            except Stop as e:
                say(f"  the rest of this part needs that: {e}")
            except Exception as e:
                traceback.print_exc()
                self.check(f"{title}: the test ran to its end", False, f"{type(e).__name__}: {e}")
        self.lab.flow, self.lab.thread = guarded, None
        res = self.lab.boot(label)
        if self.lab.thread:
            self.lab.thread.join(60)
        self.check(f"{title}: the device booted, stayed up and shut down cleanly", not res["error"], res["error"] or f"{res['seconds']:.0f} s")
        report, _ = self.lab.collect(res, 2)
        if report:
            before, after = ({u: v.get("NRestarts") for u, v in test_boot.judge.show_blocks(report.text(n)).items()} for n in ("units", "units_after"))
            changed = [f"{u}: {before.get(u)} -> {n}" for u, n in after.items() if n != before.get(u)]
            self.check(f"{title}: no service crashed or restarted meanwhile", after and not changed, "; ".join(changed))
        return not res["error"]

    def everything(self):
        self.browser = hq.Browser(self.stack)
        self.browser.sign_in()
        say("HQ         is up, administrator signed in")
        self.lab.fresh_disk()
        self.lab.set_actions(2, [])
        ok = self.power_up("first", "first power-up", self.first_boot)
        if not ok or not self.id or self.link_never_worked():
            self.check("second power-up", False, "not run: the first part did not get far enough")
            return
        self.lab.set_actions(2, [])
        self.power_up("second", "second power-up", self.second_boot)

    def link_never_worked(self):
        return not any(c["name"] == "device is online in HQ" and c["ok"] for c in self.check.items)


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--board", default="kv260")
    p.add_argument("--image", default="zion-image-production")
    p.add_argument("--image-dir", help="directory with the built image (default: this checkout's build)")
    p.add_argument("--build-dir", help="build tree with the Xilinx QEMU (used when IMAGE_DIR is not inside one)")
    p.add_argument("--hq-dir", default=str(test_boot.ROOT.parent / "Zion-HQ"), help="Zion-HQ checkout")
    p.add_argument("--work", help="scratch and report directory (default: test-boot/<board>-hq)")
    p.add_argument("--timeout", type=int, default=3000, help="seconds for one power-up with all its steps")
    p.add_argument("--card-gib", type=int, default=32, help="size of the emulated SD card")
    p.add_argument("--kas-image", default="zion-kas:latest")
    p.add_argument("--hq-image", default="zionhq-devtest", help="name for the HQ images that are built")
    p.add_argument("--name-prefix", default="zion-", help="for container and network names")
    args = p.parse_args()
    # What test-boot's lab wants to know and this test does not vary.
    args.max_wait, args.settle, args.slot_switch, args.debug_mask, args.layer = 120, 5, False, [], None
    args.image_dir = args.image_dir or test_boot.ROOT / "build/tmp/deploy/images" / test_boot.machine_of(args.board)
    args.work = args.work or str(test_boot.ROOT / "test-boot" / f"{args.board}-hq")
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))

    project = f"{args.name_prefix}devhq-{os.getpid()}"
    stack = hq.Stack(args.hq_dir, Path(args.work).resolve() / "hq", project, args.hq_image)
    lab = Lab(args, stack.network)
    try:
        lab.prepare()
        say("HQ         starting")
        stack.start()
        test = Test(lab, stack)
        try:
            test.everything()
        finally:
            for service in ("gateway", "api"):
                (lab.work / f"hq-{service}.log").write_text(stack.logs(service))
        failed = test.check.failed
        (lab.work / "report.json").write_text(json.dumps(
            {"board": args.board, "image": args.image, "image_dir": str(lab.image_dir), "passed": not failed, "checks": test.check.items}, indent=2) + "\n")
        say(f"\nreport     {lab.work}/report.json, boot-*/ and hq-*.log")
        say(f"RESULT     {f'FAIL: {len(failed)} of' if failed else 'PASS: all'} {len(test.check.items)} checks{' failed' if failed else ''}")
        return 1 if failed else 0
    finally:
        lab.kill()
        for f in ("master.img", "disk.img", "plan", "debugfs.cmd"):
            (lab.work / f).unlink(missing_ok=True)
        stack.stop()


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (test_boot.TestError, hq.HqError) as e:
        print(f"ERROR: {e}", file=sys.stderr)
        sys.exit(2)
