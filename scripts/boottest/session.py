"""One operator session on the device's web interface, for test-update.py.

Runs in the QEMU container. Reads one JSON request per line on stdin and answers
each with one JSON line:
  {"method": "GET", "path": "/updates/status", "data": null}  -> {"status": 200, "body": ...}
  {"upload": "/w/good.swu"}   -> the device's verdict, sent the way the update page does
"""
import http.client
import json
import os
import ssl
import sys
import time

import client


class Web:
    def __init__(self):
        self.cookie, self.conn, self.connects = None, None, 0

    def send(self, method, path, body, headers):
        # One connection for many requests, as a browser does: a TLS handshake
        # takes the emulated CPU about a second.
        for attempt in (1, 2):
            if not self.conn:
                self.connects += 1
                self.conn = http.client.HTTPSConnection(*client.HTTPS, timeout=120, context=ssl._create_unverified_context())
            try:
                self.conn.request(method, path, body, {"host": "zion-device", **headers, **({"cookie": self.cookie} if self.cookie else {})})
                r = self.conn.getresponse()
                text = r.read().decode("utf-8", "replace")
                for k, v in r.getheaders():
                    if k.lower() == "set-cookie":
                        self.cookie = v.split(";")[0]
                return r.status, text
            except (OSError, http.client.HTTPException):
                self.conn.close()
                self.conn = None
                if attempt == 2:
                    raise

    def call(self, method, path, data=None, raw=None):
        headers = {}
        if method != "GET":
            headers["x-csrf-token"] = json.loads(self.send("GET", "/api/v1/auth/whoami", None, {})[1])["csrf"]
        headers["content-type"] = "application/octet-stream" if raw is not None else "application/json"
        body = raw if raw is not None else None if data is None else json.dumps(data)
        status, text = self.send(method, "/api/v1" + path, body, headers)
        try:
            return status, json.loads(text)
        except ValueError:
            return status, {"error": text}

    def upload(self, path):
        t0, size = time.monotonic(), os.path.getsize(path)
        status, r = self.call("POST", "/updates/upload", {"filename": os.path.basename(path), "size_bytes": size})
        if status != 200:
            return {"state": "refused", "error": f"{status} {r.get('error')}"}
        url, piece, at = f"/updates/upload/{r['upload_id']}", r["piece_bytes"], 0
        with open(path, "rb") as f:
            while data := f.read(piece):
                status, r = self.call("PUT", f"{url}?offset={at}", raw=data)
                if status != 200:
                    return {"state": "failed", "error": f"{status} {r.get('error')} at byte {at}"}
                at += len(data)
        sent = time.monotonic() - t0
        while True:
            status, r = self.call("GET", url)
            if status != 200 or r["state"] in ("done", "failed"):
                return {**r, "http": status, "sent_seconds": round(sent), "seconds": round(time.monotonic() - t0)}
            time.sleep(1)


web = Web()
for line in sys.stdin:
    req = json.loads(line)
    try:
        if "upload" in req:
            out = web.upload(req["upload"])
        else:
            status, body = web.call(req["method"], req["path"], req.get("data"))
            out = {"status": status, "body": body, "connects": web.connects}
    except (OSError, ValueError, KeyError, http.client.HTTPException) as e:
        out = {"exception": f"{type(e).__name__}: {e}"}
    print(json.dumps(out), flush=True)
