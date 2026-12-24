"""One request to the device's web interface, from where the operator is.

Runs in the QEMU container, whose loopback port 18443 is the device's 8443.
Request and answer are JSON on stdin and stdout.
"""
import http.client
import json
import ssl
import sys

req = json.load(sys.stdin)
# The certificate is self-signed on first boot; there is nothing to check it against.
conn = http.client.HTTPSConnection("127.0.0.1", 18443, timeout=req["timeout"], context=ssl._create_unverified_context())
conn.request(req["method"], req["path"], req["body"], {"host": "zion-device", "content-type": "application/json", **req["headers"]})
r = conn.getresponse()
json.dump({"status": r.status, "cookie": r.getheader("set-cookie"), "body": r.read(1 << 20).decode("utf-8", "replace")}, sys.stdout)
