"""The operator's side of the boot test: talks to the device over its emulated
network, from outside, as a browser on the LAN would.

Runs in the QEMU container. Reads a request as JSON on stdin, prints the probes
as JSON: name -> body, name.http -> status code (or the error).

client.py --done <token>: tells the device, which polls port 7777, to go on.
"""
import http.client
import json
import re
import socket
import ssl
import sys
import time

HTTP, HTTPS = ("127.0.0.1", 18080), ("127.0.0.1", 18443)
probes = {}


def request(tls, method, path, body=None, headers=()):
    if tls:
        # The certificate is self-signed on first boot; there is nothing to check it against.
        ctx = ssl._create_unverified_context()
        conn = http.client.HTTPSConnection(*HTTPS, timeout=30, context=ctx)
    else:
        conn = http.client.HTTPConnection(*HTTP, timeout=10)
    try:
        conn.request(method, path, body, {"host": "zion-device", "content-type": "application/json", **dict(headers)})
        r = conn.getresponse()
        return r.status, r.getheaders(), r.read(1 << 20).decode("utf-8", "replace")
    finally:
        conn.close()


class Session:
    def __init__(self):
        self.cookie = None

    def call(self, name, method, path, data=None):
        try:
            head = {"cookie": self.cookie} if self.cookie else {}
            _, _, who = request(True, "GET", "/api/v1/auth/whoami", headers=head.items())
            head["x-csrf-token"] = json.loads(who)["csrf"]
            code, headers, text = request(True, method, "/api/v1" + path, None if data is None else json.dumps(data), head.items())
            for k, v in headers:
                if k.lower() == "set-cookie":
                    self.cookie = v.split(";")[0]
            probes[name], probes[name + ".http"] = text, str(code)
        except (OSError, ValueError, KeyError, http.client.HTTPException) as e:
            probes[name], probes[name + ".http"] = "", f"{type(e).__name__}: {e}"


def web():
    for _ in range(10):
        try:
            code = str(request(True, "GET", "/")[0])
            break
        except (OSError, http.client.HTTPException) as e:
            code = f"{type(e).__name__}: {e}"
            time.sleep(2)
    probes["https"] = code
    lines = []
    for label, method, path, body in (("GET", "GET", "/", None), ("API", "GET", "/api/v1/auth/whoami", None),
                                      ("POST", "POST", "/api/v1/auth/login", "{}")):
        try:
            status, headers, _ = request(False, method, path, body)
            location = next((v for k, v in headers if k.lower() == "location"), "-")
            lines.append(f"{label} {status} {location}")
        except (OSError, http.client.HTTPException) as e:
            lines.append(f"{label} {type(e).__name__} -")
    probes["http80"] = "\n".join(lines)


def main():
    req = json.load(sys.stdin)
    account = {"username": req["user"], "password": req["password"]}
    web()
    s = Session()
    if "admin" in req["actions"]:
        # Without the setup code nobody may claim the device.
        intruder = {**account, "username": "intruder"}
        Session().call("claim_nocode", "POST", "/auth/first-boot", intruder)
        Session().call("claim_wrongcode", "POST", "/auth/first-boot", {**intruder, "setup_code": "0000000000"})
        s.call("claim", "POST", "/auth/first-boot", {**account, "setup_code": req["setup_code"]})
        s.call("setting_get", "GET", "/settings")
        s.call("setting_put", "PUT", "/settings", {"hostname": req["hostname"]})
        try:
            pending = json.loads(probes["setting_put"]).get("pending")
        except (ValueError, AttributeError):
            pending = None
        if pending:             # undone by the device unless it is confirmed; 503 until it is applied
            for _ in range(30):
                s.call("setting_confirm", "POST", "/settings/confirm", {"change_id": pending["change_id"]})
                if probes["setting_confirm.http"] != "503":
                    break
                time.sleep(1)
    if "verify" in req["actions"]:
        s.call("login", "POST", "/auth/login", account)
        s.call("setting_get", "GET", "/settings")
        # No spaces, so that the reader need not parse it.
        probes["setting_get"] = re.sub(r'":\s+', '":', probes["setting_get"])
    json.dump(probes, sys.stdout)


def done(token):
    with socket.create_server(("127.0.0.1", 7777)) as server:
        while True:         # until the container ends
            conn, _ = server.accept()
            with conn:
                conn.sendall(f"done {token}\n".encode())


if __name__ == "__main__":
    if sys.argv[1:2] == ["--done"]:
        done(sys.argv[2])
    else:
        main()
