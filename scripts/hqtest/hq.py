"""A throwaway Zion-HQ production stack, and an administrator signed in to it.

The stack is Zion-HQ's own docker/docker-compose.yml with generated secrets.
Inside its network the public addresses are https://hq.test:8443 (web),
https://hq.test:9443 (files) and gateway.hq.test:50051 (devices); this script
reaches them through free loopback ports of the host.
"""
import html
import http.client
import json
import os
import re
import secrets
import shutil
import socket
import ssl
import subprocess
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit

WEB = "https://hq.test:8443"
GATEWAY = "gateway.hq.test:50051"
ADMIN = "admin@example.com"


class HqError(Exception):
    pass


def free_ports(count):
    socks = [socket.create_server(("127.0.0.1", 0)) for _ in range(count)]
    ports = [s.getsockname()[1] for s in socks]
    for s in socks:
        s.close()
    return ports


class Stack:
    def __init__(self, hq_dir, work, project, image):
        self.docker_dir = Path(hq_dir).resolve() / "docker"
        if not (self.docker_dir / "docker-compose.yml").is_file():
            raise HqError(f"no Zion-HQ checkout at {hq_dir}: set HQ_DIR=")
        self.work, self.project = Path(work).resolve(), project
        shutil.rmtree(self.work, ignore_errors=True)
        self.work.mkdir(parents=True, mode=0o700)
        self.network = f"{project}_edge"
        web, files, gateway = free_ports(3)
        self.ports = {("hq.test", 8443): web, ("hq.test", 9443): files}
        self.env = {**os.environ, "ZIONHQ_IMAGE": image, "ZIONHQ_BIND_ADDR": "127.0.0.1",
                    "ZIONHQ_TLS_DIR": str(self.work / "certs"), "ZIONHQ_HTTPS_PORT": str(web),
                    "ZIONHQ_S3_PORT": str(files), "ZIONHQ_GATEWAY_PORT": str(gateway)}
        self.env_file = self.work / "env"
        self.settings = {}

    def _run(self, *cmd, env=None, input=None, timeout=900):
        r = subprocess.run(cmd, env=env or self.env, input=input, capture_output=True, text=True, timeout=timeout)
        if r.returncode:
            raise HqError(f"{' '.join(map(str, cmd[:1] + cmd[-3:]))}: {(r.stderr or r.stdout).strip()[-600:]}")
        return r.stdout

    def compose(self, *cmd, **kw):
        return self._run("docker", "compose", "-p", self.project, "-f", str(self.docker_dir / "docker-compose.yml"),
                         "-f", str(self.work / "names.yml"), "--env-file", str(self.env_file), *cmd, **kw)

    def certs(self, where, *names):
        self._run(str(self.docker_dir / "make-certs.sh"), *names, env={**self.env, "ZIONHQ_TLS_DIR": str(where)})
        return (where / "ca.crt").read_text()

    def start(self):
        self.ca = self.certs(self.work / "certs", "hq.test", "gateway.hq.test")
        self.other_ca = self.certs(self.work / "other", "gateway.hq.test")
        self._run(str(self.docker_dir / "make-env.sh"), "hq.test", ADMIN, str(self.env_file))
        text = self.env_file.read_text()
        for name, url in (("ZIONHQ_PUBLIC_URL", WEB), ("ZIONHQ_S3_PUBLIC_ENDPOINT_URL", "https://hq.test:9443")):
            text = re.sub(rf"^{name}=.*$", f"{name}={url}", text, flags=re.M)
        self.env_file.write_text(text)
        self.settings = dict(line.split("=", 1) for line in text.splitlines() if "=" in line and line[0] != "#")
        (self.work / "names.yml").write_text(
            "services:\n  web: {networks: {edge: {aliases: [hq.test]}}}\n"
            "  gateway: {networks: {edge: {aliases: [gateway.hq.test]}}}\n")
        self.compose("build", "--quiet", timeout=1800)
        self.compose("up", "-d", "--wait", "--wait-timeout", "400")

    def stop(self):
        if self.env_file.is_file() and (self.work / "names.yml").is_file():
            self.compose("down", "-v", "--timeout", "10")

    def logs(self, service):
        return self.compose("logs", "--no-color", service)

    def sql(self, statement):
        """Rows as lists of text, straight from HQ's database."""
        out = self.compose("exec", "-T", "postgres", "psql", "-U", "postgres", "-d", self.settings["ZIONHQ_DB_NAME"],
                           "-v", "ON_ERROR_STOP=1", "-qAt", "-F", "\t", input=statement)
        return [line.split("\t") for line in out.splitlines()]

    def object_size(self, key):
        """Bytes stored under a key of the bucket, as object storage says."""
        user, password = self.settings.get("ZIONHQ_S3_ADMIN_USER", "zionhq-admin"), self.settings["ZIONHQ_S3_ADMIN_PASSWORD"]
        out = self.compose("exec", "-T", "-e", "MC_CONFIG_DIR=/tmp/mc", "-e", f"MC_HOST_hq=http://{user}:{password}@127.0.0.1:9000",
                           "minio", "mc", "stat", "--json", f"hq/{self.settings['ZIONHQ_S3_BUCKET']}/{key}")
        return json.loads(out)["size"]


class Browser:
    """An administrator's browser: cookies, the private CA, and nothing else."""

    def __init__(self, stack):
        self.stack = stack
        self.tls = ssl.create_default_context(cadata=stack.ca)
        self.cookies = {}

    def request(self, method, url, data=None, form=None):
        u = urlsplit(url)
        sock = socket.create_connection(("127.0.0.1", self.stack.ports[u.hostname, u.port]), timeout=60)
        conn = http.client.HTTPSConnection(u.hostname, u.port, timeout=60)
        conn.sock = self.tls.wrap_socket(sock, server_hostname=u.hostname)
        head, body = {}, None
        if self.cookies:
            head["cookie"] = "; ".join(f"{k}={v}" for k, v in self.cookies.items())
        if form is not None:
            head["content-type"], body = "application/x-www-form-urlencoded", urlencode(form)
        elif data is not None:
            head["content-type"], body = "application/json", json.dumps(data)
        try:
            conn.request(method, u.path + (f"?{u.query}" if u.query else ""), body, head)
            r = conn.getresponse()
            for line in r.headers.get_all("set-cookie") or []:
                name, _, value = line.split(";")[0].partition("=")
                self.cookies[name] = value
            return r.status, r.getheader("location"), r.read().decode("utf-8", "replace")
        finally:
            conn.close()

    def api(self, method, path, data=None, ok=(200, 201, 202)):
        status, _, text = self.request(method, f"{WEB}/api{path}", data)
        if status not in ok:
            raise HqError(f"{method} {path}: {status} {text[:300]}")
        return json.loads(text) if text else None

    def sign_in(self):
        """Like a browser, including the forced change of the first password."""
        def action(page):
            found = re.search(r'<form[^>]*\baction="([^"]+)"', page)
            if not found:
                raise HqError(f"no sign-in form: {page[:200]}")
            return html.unescape(found[1])

        def submit(url, form):
            status, where, page = self.request("POST", url, form=form)
            while status in (302, 303) and not where.startswith(f"{WEB}/auth/callback"):
                url = urljoin(url, where)
                status, where, page = self.request("GET", url)
            return where, page

        _, _, page = self.request("GET", self.api("GET", "/auth/login")["authorization_url"])
        _, page = submit(action(page), {"username": ADMIN, "password": self.stack.settings["ZIONHQ_ADMIN_INITIAL_PASSWORD"]})
        password = secrets.token_hex(12)
        where, page = submit(action(page), {"password-new": password, "password-confirm": password})
        if not where:
            raise HqError(f"sign-in did not finish: {page[:200]}")
        query = parse_qs(urlsplit(where).query)
        self.api("POST", "/auth/callback?" + urlencode({"code": query["code"][0], "state": query["state"][0]}))
